# Releasing

Pushing a `vX.Y.Z` tag runs the tests, publishes the application to the AWS Serverless
Application Repository (SAR) and creates a GitHub release with `unlock.sh` attached.

```bash
git tag v0.1.0
git push origin v0.1.0
```

Versions follow [SemVer](https://semver.org). Bump the major version when a parameter, an
output or the DynamoDB format changes in an incompatible way.

## One-time setup

The publisher account ID is part of the public application ID: moving to another account
later breaks the links and templates of existing users.

1. Make the GitHub repository public, then get the repository part of its OIDC subject.
   Repositories created after July 15, 2026 include numeric IDs:

   ```bash
   curl -s https://api.github.com/repos/npellegrin/aws-alb-autolock \
     | jq -r '"repo:\(.owner.login)@\(.owner.id)/\(.name)@\(.id)"'
   ```

   For older repositories, use `repo:npellegrin/aws-alb-autolock`.

2. Create the bucket and the role, in the publisher account. Add
   `CreateOidcProvider=false` if the account already has the GitHub OIDC provider:

   ```bash
   aws cloudformation deploy --region us-east-1 --stack-name aws-alb-autolock-publisher \
     --template-file release/publisher.yaml --capabilities CAPABILITY_IAM \
     --parameter-overrides GitHubSubject=<subject>
   aws cloudformation describe-stacks --region us-east-1 \
     --stack-name aws-alb-autolock-publisher --query "Stacks[0].Outputs" --output table
   ```

3. In the GitHub repository settings, create the Actions variables `SAR_ROLE_ARN` and
   `SAR_BUCKET` from these outputs. Restrict who can create `v*` tags with a tag ruleset.

4. Push the first tag. The application is private at first: test it from the SAR console,
   then make it public:

   ```bash
   aws serverlessrepo put-application-policy --region us-east-1 \
     --application-id arn:aws:serverlessrepo:us-east-1:<PUBLISHER_ACCOUNT_ID>:applications/aws-alb-autolock \
     --statements 'Principals=*,Actions=Deploy'
   ```

5. Replace `<PUBLISHER_ACCOUNT_ID>` in the main README.
