# aws-alb-autolock

Locks an existing AWS Application Load Balancer (ALB) as soon as a new entry appears in a vulnerability RSS/Atom feed. Only a human can reopen it.

```mermaid
flowchart LR
  E[EventBridge, every minute] --> P[Poll Lambda]
  F[RSS feed] --> P
  P <--> D[(DynamoDB: seen and pending entries)]
  P -->|503 rule, priority 1| A[ALB]
  P --> S[SNS, email]
  H[Human, after patching] --> U[Unlock Lambda]
  U <--> D
  U -->|deletes the rule| A
  U --> S
```

## How it works

- **Lock**: a priority 1 rule on every HTTP/HTTPS listener answers 503 to all requests.
  Existing rules are shifted by one when needed; their order is preserved.
- **Lock page**: `src/lock_page.html` (open it in a browser to preview it). CSS and JS must
  stay inline, and the whole file is limited to 1024 bytes by the ALB.
- **First run**: entries already in the feed become the baseline and lock nothing.
- **Separation of privileges**: the Poll Lambda cannot delete rules. Only the Unlock
  Lambda can, and only lock rules.
- **New CVE while patching**: unlocking is refused until every pending entry is
  acknowledged.
- **Lock removed by hand**: it is restored within a minute while an entry is pending.
- **Feed down**: the ALB stays open and an alarm fires after about 5 minutes.

## Deployment

### From the AWS console

Open the application in the [Serverless Application Repository](https://serverlessrepo.aws.amazon.com/applications/us-east-1/<PUBLISHER_ACCOUNT_ID>/aws-alb-autolock),
select the region of the ALB, fill in the parameters and deploy. The console prefixes the
stack name with `serverlessrepo-`.

### From a CI/CD pipeline

Reference a fixed version in a template of your own:

```yaml
AWSTemplateFormatVersion: "2010-09-09"
Transform: AWS::Serverless-2016-10-31
Resources:
  AlbLock:
    Type: AWS::Serverless::Application
    Properties:
      Location:
        ApplicationId: arn:aws:serverlessrepo:us-east-1:<PUBLISHER_ACCOUNT_ID>:applications/aws-alb-autolock
        SemanticVersion: 0.1.0
      Parameters:
        AlbArn: <AlbArn>
        FeedUrl: <FeedUrl>
        AlertEmail: <AlertEmail>
        Mode: DRY_RUN
Outputs:
  LockStackName:
    Description: Stack name to give to unlock.sh
    Value: !Select [1, !Split ["/", !Ref AlbLock]]
```

Then deploy it, for example from GitLab CI with
[OIDC authentication](https://docs.gitlab.com/ci/cloud_services/aws/):

```yaml
deploy:
  image:
    name: amazon/aws-cli
    entrypoint: [""]
  id_tokens:
    AWS_TOKEN:
      aud: https://gitlab.com
  variables:
    AWS_ROLE_ARN: <DeployRoleArn>
    AWS_DEFAULT_REGION: <AlbRegion>
    AWS_WEB_IDENTITY_TOKEN_FILE: /tmp/aws-token
  script:
    - echo "$AWS_TOKEN" > "$AWS_WEB_IDENTITY_TOKEN_FILE"
    - aws cloudformation deploy --stack-name alb-lock --template-file template.yaml
      --capabilities CAPABILITY_IAM CAPABILITY_AUTO_EXPAND
  rules:
    - if: $CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH
```

### From source

Needed to customize the lock page. Requirements: AWS CLI v2, AWS SAM CLI, Python 3.13 (or
`sam build --use-container`).

```bash
sam build
sam deploy --guided --stack-name rss-alb-lock --capabilities CAPABILITY_IAM
```

### Parameters

| Parameter | Purpose |
|---|---|
| `AlbArn` | ARN of the ALB to protect (same account, same region) |
| `FeedUrl` | HTTPS URL of the feed |
| `EntryFilter` | Optional case-insensitive regex (e.g. `nginx\|openssl`). Empty: every new entry locks |
| `Mode` | `DRY_RUN` (default, alerts only) or `ENFORCE` (locks) |
| `AlertEmail` | Alert recipient |

Then:

1. Confirm the subscription received by email, otherwise no alert is delivered.
2. Attach the `UnlockOperatorPolicyArn` policy (stack output) to the people allowed to
   unlock.
3. Start with a few days in `DRY_RUN` to count the locks that would have happened, then
   redeploy in `ENFORCE`.

### Choosing the feed

With a general-purpose feed, every publication takes the service down, even for a product
you do not use. Prefer the feed of the vendor of your exposed software, or set
`EntryFilter`. Beware: an overly strict filter misses any CVE whose text does not contain
the expected word.

## Drill (non-production)

In `ENFORCE` mode, this command **really takes down** the ALB:

```bash
FN=$(aws cloudformation describe-stacks --stack-name rss-alb-lock \
  --query "Stacks[0].Outputs[?OutputKey=='PollFunctionName'].OutputValue" --output text)
aws lambda invoke --function-name "$FN" --cli-binary-format raw-in-base64-out \
  --payload '{"test_entry":"drill"}' /dev/stdout
```

## Unlocking

With AWS CLI v2 and jq, run `scripts/unlock.sh` (also attached to each
[GitHub release](https://github.com/npellegrin/aws-alb-autolock/releases)) with the name of
the stack:

```bash
bash scripts/unlock.sh rss-alb-lock
```

The script lists pending entries, asks for a reason and a confirmation, then reopens the
ALB. Since the ALB is closed to everyone, test the patch directly on the targets first.

From the Lambda console (Unlock function, Test tab), send `{}` to list the entries, then:

```json
{"acknowledge": ["id1", "id2"], "operator": "First Last", "reason": "patch applied"}
```

`operator` is self-declared. For proof of identity, enable CloudTrail Lambda data events
on this function.

## Limitations

- RSS is not push-based: expect about one minute after publication in the feed, plus any vendor delay.
- Updating an existing entry (same `guid`) does not lock again.
- WebSockets and in-flight requests are not interrupted.
- Only traffic through the ALB is blocked, not direct access to the targets.
- Anyone with administrator rights on the account can bypass the system.
- If the ALB is managed by Terraform or CloudFormation, the lock rule and shifted priorities show up as drift. Avoid deploying the ALB while it is locked.
- Keep at least one free rule per listener in the ALB rule quota.
- **Unlock before deleting the stack**, otherwise the 503 rule stays in place.

## Tests

```bash
pip install -r tests/requirements.txt
pytest
```

To test on real AWS resources with a fake feed, see [tests/e2e](tests/e2e/README.md).

## Releasing

See [release](release/README.md).

## License

[Apache-2.0](LICENSE)
