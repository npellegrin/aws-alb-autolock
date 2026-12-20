#!/usr/bin/env bash
# Controls the fake RSS feed of the test stack (requires AWS CLI v2).
# Usage: tests/e2e/feed.sh reset              upload the initial feed (feed.xml)
#        tests/e2e/feed.sh publish "title"    add a new entry with a unique identifier
# The stack name can be overridden with TEST_STACK.
set -euo pipefail

stack="${TEST_STACK:-rss-alb-lock-test}"

item() {
  local title="$1" guid
  guid="test-$(date +%s%N)"
  title="${title//&/"&amp;"}"
  title="${title//</"&lt;"}"
  printf '<item><title>%s</title><link>https://example.com/%s</link><guid isPermaLink="false">%s</guid></item>\n' \
    "$title" "$guid" "$guid"
}

upload() {
  aws s3 cp - "$feed" --content-type application/rss+xml
}

case "${1:-}" in
  reset) ;;
  publish) : "${2:?Missing entry title}" ;;
  *) sed -n '2,5s/^# //p' "$0" >&2; exit 2 ;;
esac

bucket="$(aws cloudformation describe-stacks --stack-name "$stack" \
  --query "Stacks[0].Outputs[?OutputKey=='FeedBucketName'].OutputValue" --output text)"
feed="s3://$bucket/feed.xml"

if [[ "$1" == reset ]]; then
  upload < "$(dirname "$0")/feed.xml"
else
  current="$(aws s3 cp "$feed" -)"
  printf '%s%s\n</channel></rss>\n' "${current%</channel>*}" "$(item "$2")" | upload
fi
