#!/bin/sh
# Publish the imported workflows, called workflows first. Importing unpublishes them.
set -eu
for id in PostMeetingResolution PostMeetingExtraction PostMeetingDeliveryHandoff \
          PostMeetingPipeline PostMeetingRecordingPipeline PostMeetingReview \
          PostMeetingIntegratedRecordingForm; do
  n8n publish:workflow --id="$id"
done
if [ -n "${SLACK_BOT_TOKEN:-}" ]; then
  n8n publish:workflow --id=PostMeetingSlackIntake
else
  echo "SLACK_BOT_TOKEN is empty: Post-meeting · Slack recording stays unpublished"
fi
