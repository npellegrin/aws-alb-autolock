import importlib
import os
import sys
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
REGION = "eu-west-3"


def rss(*items):
    body = "".join(
        f"<item><guid>{g}</guid><title>{t}</title><link>https://x.test/{g}</link></item>"
        for g, t in items)
    return f"<rss version='2.0'><channel><title>f</title>{body}</channel></rss>".encode()


@pytest.fixture
def env(monkeypatch):
    for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(key, "test")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    with mock_aws():
        ec2 = boto3.client("ec2")
        vpc = ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
        subnets = [ec2.create_subnet(VpcId=vpc, CidrBlock=f"10.0.{i}.0/24",
                                     AvailabilityZone=REGION + z)["Subnet"]["SubnetId"]
                   for i, z in enumerate("ab")]
        elb = boto3.client("elbv2")
        alb = elb.create_load_balancer(Name="a", Subnets=subnets)["LoadBalancers"][0]["LoadBalancerArn"]
        target = elb.create_target_group(Name="t", Protocol="HTTP", Port=80, VpcId=vpc)
        forward = [{"Type": "forward",
                    "TargetGroupArn": target["TargetGroups"][0]["TargetGroupArn"]}]
        listeners = [elb.create_listener(LoadBalancerArn=alb, Protocol="HTTP", Port=p,
                                         DefaultActions=forward)["Listeners"][0]["ListenerArn"]
                     for p in (80, 8080)]
        # The first listener already has rules at priorities 1, 2 and 5.
        for priority in (1, 2, 5):
            elb.create_rule(ListenerArn=listeners[0], Priority=priority, Actions=forward,
                            Conditions=[{"Field": "path-pattern", "Values": [f"/p{priority}"]}])
        boto3.client("dynamodb").create_table(
            TableName="state", BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}])
        topic = boto3.client("sns").create_topic(Name="t")["TopicArn"]
        os.environ.update(ALB_ARN=alb, FEED_URL="https://feed.test/rss", TABLE_NAME="state",
                          TOPIC_ARN=topic, MODE="ENFORCE", ENTRY_FILTER="")
        import app
        app = importlib.reload(app)
        app.listeners = listeners
        app.mails = []
        monkeypatch.setattr(app, "notify", lambda subject, body: app.mails.append(subject))
        app.set_feed = lambda *items: monkeypatch.setattr(app, "fetch_feed", lambda: rss(*items))
        yield app


def layout(app, index):
    """Return the listener rules as [(priority, path)]."""
    rules = app.custom_rules(app.listeners[index])
    return sorted((int(r["Priority"]),
                   (r["Conditions"][0].get("Values")
                    or r["Conditions"][0]["PathPatternConfig"]["Values"])[0]) for r in rules)


def locked(app):
    return all((1, "*") in layout(app, i) for i in range(2))


def unlock(app, **extra):
    ids = [e["id"] for e in app.unlock_handler({}, None)["pending"]]
    return app.unlock_handler(
        {"acknowledge": ids, "operator": "alice", "reason": "patch", **extra}, None)


def start(app):
    app.set_feed(("1", "CVE-2026-0001"))
    app.poll_handler({}, None)


def test_first_run_is_baseline_only(env):
    start(env)
    assert not locked(env) and env.mails == []


def test_unchanged_feed_does_nothing(env):
    start(env)
    env.poll_handler({}, None)
    assert not locked(env)


def test_new_entry_locks_and_preserves_rule_order(env):
    start(env)
    env.set_feed(("2", "CVE-2026-0002"), ("1", "CVE-2026-0001"))
    env.poll_handler({}, None)
    assert layout(env, 0) == [(1, "*"), (2, "/p1"), (3, "/p2"), (5, "/p5")]
    assert layout(env, 1) == [(1, "*")]
    assert len(env.mails) == 1
    env.poll_handler({}, None)  # idempotent
    assert len(layout(env, 1)) == 1 and len(env.mails) == 1


def test_unlock_removes_only_lock_and_stays_unlocked(env):
    start(env)
    env.set_feed(("2", "CVE-2026-0002"))
    env.poll_handler({}, None)
    assert unlock(env)["status"] == "UNLOCKED"
    assert layout(env, 0) == [(2, "/p1"), (3, "/p2"), (5, "/p5")]
    assert layout(env, 1) == []
    env.poll_handler({}, None)
    assert not locked(env)
    env.set_feed(("1", "CVE-2026-0001"))  # old entry showing up again
    env.poll_handler({}, None)
    assert not locked(env)


def test_unlock_refused_when_another_cve_is_pending(env):
    start(env)
    env.set_feed(("2", "CVE-2"))
    env.poll_handler({}, None)
    ids = [e["id"] for e in env.unlock_handler({}, None)["pending"]]
    env.set_feed(("3", "CVE-3"), ("2", "CVE-2"))
    env.poll_handler({}, None)
    result = env.unlock_handler({"acknowledge": ids, "operator": "a", "reason": "b"}, None)
    assert result["status"] == "REFUSED" and result["pending"][0]["title"] == "CVE-3"
    assert locked(env)


def test_unlock_requires_operator_and_reason(env):
    start(env)
    env.set_feed(("2", "CVE-2"))
    env.poll_handler({}, None)
    assert unlock(env, reason=" ")["status"] == "REFUSED"
    assert locked(env)


def test_concurrent_cve_during_unlock_aborts(env, monkeypatch):
    start(env)
    env.set_feed(("2", "CVE-2"))
    env.poll_handler({}, None)
    stale = env.load_state()
    env.set_feed(("3", "CVE-3"), ("2", "CVE-2"))
    env.poll_handler({}, None)
    ids = [e["id"] for e in stale["pending"]]
    monkeypatch.setattr(env, "load_state", lambda: stale)
    with pytest.raises(Exception, match="ConditionalCheckFailed"):
        env.unlock_handler({"acknowledge": ids, "operator": "a", "reason": "b"}, None)
    assert locked(env)


def test_failed_lock_is_retried_even_if_feed_is_down(env, monkeypatch):
    start(env)
    env.set_feed(("2", "CVE-2"))
    real = env.lock_listener

    def broken(arn):
        if arn == env.listeners[0]:
            raise RuntimeError("boom")
        return real(arn)

    monkeypatch.setattr(env, "lock_listener", broken)
    with pytest.raises(RuntimeError):
        env.poll_handler({}, None)
    assert layout(env, 1) == [(1, "*")]  # the other listener is locked anyway
    assert env.mails[0].startswith("ALB lock FAILED")
    monkeypatch.setattr(env, "lock_listener", real)

    def feed_down():
        raise OSError("feed unreachable")

    monkeypatch.setattr(env, "fetch_feed", feed_down)
    with pytest.raises(OSError):
        env.poll_handler({}, None)
    assert locked(env) and env.mails[-1].startswith("ALB LOCKED")


def test_manually_deleted_lock_is_restored(env):
    start(env)
    env.set_feed(("2", "CVE-2"))
    env.poll_handler({}, None)
    env.unlock_alb()
    env.poll_handler({}, None)
    assert locked(env) and env.mails[-1].startswith("ALB RE-LOCKED")


def test_filter(env, monkeypatch):
    monkeypatch.setattr(env, "ENTRY_FILTER", r"nginx")
    start(env)
    env.set_feed(("2", "CVE-2 apache"))
    env.poll_handler({}, None)
    assert not locked(env)
    env.set_feed(("3", "CVE-3 NGINX"))
    env.poll_handler({}, None)
    assert locked(env)


def test_dry_run(env, monkeypatch):
    monkeypatch.setattr(env, "DRY_RUN", True)
    start(env)
    env.set_feed(("2", "CVE-2"))
    env.poll_handler({}, None)
    assert not locked(env) and env.mails[0].startswith("[DRY RUN]")


def test_drill_before_first_poll_keeps_baseline(env):
    env.poll_handler({"test_entry": "drill"}, None)
    assert locked(env)
    start(env)
    assert unlock(env)["status"] == "UNLOCKED"
    env.poll_handler({}, None)
    assert not locked(env)


def test_parse_formats(env):
    atom = (b"<feed xmlns='http://www.w3.org/2005/Atom'><entry><id>a</id><title>T</title>"
            b"<link rel='self' href='https://no'/><link href='https://yes'/></entry></feed>")
    assert env.parse_feed(atom)[0]["link"] == "https://yes"
    rdf = (b"<rdf:RDF xmlns:rdf='http://www.w3.org/1999/02/22-rdf-syntax-ns#' "
           b"xmlns='http://purl.org/rss/1.0/'><item><title>T</title><link>https://l</link></item></rdf:RDF>")
    assert env.parse_feed(rdf)[0]["link"] == "https://l"
    with pytest.raises(ValueError):
        env.parse_feed(b"<html><body>error</body></html>")
    with pytest.raises(ValueError):
        env.parse_feed(b"<!DOCTYPE r [<!ENTITY a 'b'>]><rss/>")


def test_smoke_lock_page_fits_alb_limit():
    size = (Path(__file__).parents[1] / "src" / "lock_page.html").stat().st_size
    assert size <= 1024, f"lock_page.html is {size} bytes, the ALB limit is 1024"


def test_lock_serves_the_html_file(env):
    start(env)
    env.set_feed(("2", "CVE-2"))
    env.poll_handler({}, None)
    response = env.custom_rules(env.listeners[1])[0]["Actions"][0]["FixedResponseConfig"]
    page = Path(env.__file__).with_name("lock_page.html").read_text(encoding="utf-8")
    assert response == {"StatusCode": "503", "ContentType": "text/html", "MessageBody": page}
