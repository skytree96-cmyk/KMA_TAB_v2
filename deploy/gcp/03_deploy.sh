#!/usr/bin/env bash
# Build the image with Cloud Build and deploy it to Cloud Run. Re-run for every release.
# Usage: 03_deploy.sh            -> new revision serves all traffic
#        03_deploy.sh --preview  -> no traffic; reachable only at the tagged preview URL
source "$(dirname "$0")/common.sh"
traffic_args=()
if [[ "${1:-}" == "--preview" ]]; then
  traffic_args=(--no-traffic --tag=preview)
fi

image="$REGION-docker.pkg.dev/$PROJECT_ID/$AR_REPO/$SERVICE:$(date +%Y%m%d-%H%M%S)"

echo "== Building $image"
# The staging folder is named explicitly: with the default bucket gcloud first lists every bucket of the
# project to check ownership, which the GitHub Actions deployer (bucket-level access only) may not do.
gcloud builds submit "$REPO_ROOT" --region="$REGION" \
  --gcs-source-staging-dir="gs://${PROJECT_ID}_cloudbuild/source" \
  --service-account="projects/$PROJECT_ID/serviceAccounts/$BUILD_SA" \
  --config="$GCP_DIR/cloudbuild.yaml" --substitutions="_IMAGE=$image"

secrets="DATABASE_URL=$DB_URL_SECRET:latest"
# Only needed for an empty database; ignored once any user exists.
if secret_exists "$ADMIN_HASH_SECRET"; then
  # The GitHub Actions deployer may not change secret access; the binding exists from the first manual deploy.
  if [[ "${SKIP_SECRET_BINDING:-0}" != "1" ]]; then
    gcloud secrets add-iam-policy-binding "$ADMIN_HASH_SECRET" \
      --member="serviceAccount:$RUN_SA" --role=roles/secretmanager.secretAccessor --quiet >/dev/null
  fi
  secrets="$secrets,BOOTSTRAP_ADMIN_PASSWORD_HASH=$ADMIN_HASH_SECRET:latest"
fi
# Claude API is optional: the app falls back to rule-based text when the key,
# the credit or the monthly allocation is missing (tap/ai_client.py).
if secret_exists "$AI_KEY_SECRET"; then
  if [[ "${SKIP_SECRET_BINDING:-0}" != "1" ]]; then
    gcloud secrets add-iam-policy-binding "$AI_KEY_SECRET" \
      --member="serviceAccount:$RUN_SA" --role=roles/secretmanager.secretAccessor --quiet >/dev/null
  fi
  secrets="$secrets,ANTHROPIC_API_KEY=$AI_KEY_SECRET:latest"
fi

echo "== Deploying $SERVICE"
# Streamlit keeps per-browser state in memory over a websocket, so session
# affinity and a long request timeout are required.
# Concurrency counts requests, not people: each open browser holds one
# websocket, and every page load also fetches about 100 script files at once.
# At 30 that burst alone outgrew one instance, so Cloud Run kept adding
# instances, some page loads waited too long and failed (500), and deferred
# downloads landed on an instance that did not hold the file (2026-12-03).
# At 80 a page load fits in one instance. CPU still scales out at load: one
# vCPU served ~30 participants answering at once (load test 2026-11-03).
gcloud run deploy "$SERVICE" --image="$image" --region="$REGION" \
  --service-account="$RUN_SA" \
  --add-cloudsql-instances="$SQL_CONNECTION" \
  --set-secrets="$secrets" \
  --set-env-vars="TAP_APP_MODE=production,GITHUB_DEMO_STORE_ENABLED=false,TAP_POSTGRES_PREFLIGHT=0,BOOTSTRAP_ADMIN_LOGIN=kma.admin,TAP_LIVE_SCHEDULE=1,TAP_AI_ENABLED=${TAP_AI_ENABLED:-0}" \
  --port=8080 --cpu=1 --memory=1Gi --concurrency=80 \
  --min-instances="${MIN_INSTANCES:-1}" --max-instances="${MAX_INSTANCES:-3}" \
  --session-affinity --timeout=3600 --cpu-boost \
  --allow-unauthenticated "${traffic_args[@]}"

if [[ ${#traffic_args[@]} -gt 0 ]]; then
  gcloud run services describe "$SERVICE" --region="$REGION" --format='value(status.traffic[].url)' | tr ';' '\n' | grep preview
else
  gcloud run services describe "$SERVICE" --region="$REGION" --format='value(status.url)'
fi
