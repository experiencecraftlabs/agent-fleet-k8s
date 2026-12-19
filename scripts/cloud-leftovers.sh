#!/usr/bin/env bash
# After `make down`: asks DigitalOcean what is still billable on the account.
set -euo pipefail
if [ -z "${DIGITALOCEAN_TOKEN:-}" ] && [ -f .env ]; then set -a; . ./.env; set +a; fi
: "${DIGITALOCEAN_TOKEN:?Set DIGITALOCEAN_TOKEN in .env}"
count() {
  curl -fsS -H "Authorization: Bearer $DIGITALOCEAN_TOKEN" "https://api.digitalocean.com/v2/$1?per_page=200" \
    | python3 -c "import json,sys; d=json.load(sys.stdin); print(len(d.get('$2', [])))"
}
# DigitalOcean deletes a cluster's worker nodes in the background after the
# cluster itself is gone, so give them a few minutes before calling it a leftover.
for attempt in $(seq 1 30); do
  CLUSTERS="$(count kubernetes/clusters kubernetes_clusters)"
  BALANCERS="$(count load_balancers load_balancers)"
  VOLUMES="$(count volumes volumes)"
  DROPLETS="$(count droplets droplets)"
  [ "$CLUSTERS$DROPLETS$BALANCERS$VOLUMES" = "0000" ] && break
  [ "$attempt" = 1 ] && echo "Waiting for DigitalOcean to finish removing the cluster's nodes (up to 5 minutes)..."
  [ "$attempt" = 30 ] || sleep 10
done
echo "Still on the DigitalOcean account: $CLUSTERS clusters, $DROPLETS droplets, $BALANCERS load balancers, $VOLUMES volumes"
if [ "$CLUSTERS$DROPLETS$BALANCERS$VOLUMES" = "0000" ]; then
  echo "ok   nothing billable remains"
else
  echo "WARN something above is still there after 5 minutes and is billing. If it is not yours to keep, delete it in the control panel."
  exit 1
fi
