# Real environment test

Disposable stack: an ALB answering 200 on ports 80 and 8080, and a fake RSS feed (private S3
bucket behind CloudFront, caching disabled). It costs a few cents per hour: delete it
afterwards.

Requirements: those of the main stack, AWS credentials and a default region. Run everything
from the repository root.

## Deploy

```bash
aws cloudformation deploy --stack-name rss-alb-lock-test --template-file tests/e2e/template.yaml
tests/e2e/feed.sh reset   # before the main stack, which needs a readable feed
aws cloudformation describe-stacks --stack-name rss-alb-lock-test \
  --query "Stacks[0].Outputs" --output table
```

The last command prints the values to use in place of `<AlbArn>`, `<AlbUrl>`, `<FeedUrl>` and
`<FeedBucketName>` below.

Then deploy the main stack as described in the [main README](../../README.md#from-source), with:

- stack name: `rss-alb-lock-e2e`, to leave any existing deployment untouched;
- `AlbArn`: `<AlbArn>`;
- `FeedUrl`: `<FeedUrl>`;
- `EntryFilter`: `CRITICAL`;
- `Mode`: `ENFORCE`.

Confirm the email subscription, then wait for `Initial baseline: 2 entries` in the logs.
An entry published earlier would join the baseline and lock nothing:

```bash
sam logs --stack-name rss-alb-lock-e2e --name PollFunction --tail
```

## Test

Check the three routes of the ALB; all must answer 200:

```bash
curl -i <AlbUrl>/
curl -i <AlbUrl>/app
curl -i <AlbUrl>:8080/
```

Publish a HIGH entry. After 90 seconds, the routes must still answer 200, with no email:

```bash
tests/e2e/feed.sh publish "CVE-2099-0003 - HIGH - ExampleServer"
```

Publish a CRITICAL entry. After 90 seconds, the routes must answer 503 and an email arrives:

```bash
tests/e2e/feed.sh publish "CVE-2099-0004 - CRITICAL - ExampleServer"
```

Unlock as described in the [main README](../../README.md#unlocking), with the function name
given in the email. The routes must answer 200 again and an email arrives.

`publish` generates a new identifier each time, so the test can be repeated.

## Clean up

```bash
sam delete --stack-name rss-alb-lock-e2e
aws s3 rm "s3://<FeedBucketName>" --recursive
aws cloudformation delete-stack --stack-name rss-alb-lock-test
```
