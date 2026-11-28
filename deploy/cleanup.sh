set -euo pipefail

root=$(cd "$1" && pwd)
release=$(<"$root/current-release")
shift
compose=(docker compose --project-name showcase-backend-prod --env-file "$root/.env.prod"
    --env-file "$release/images.env" --file "$release/docker-compose.prod.yml")
"${compose[@]}" exec -T backend python src/manage.py cleanup_podcasts "$@"
if [[ $# -eq 0 ]]; then
    "${compose[@]}" exec -T backend python src/manage.py clearsessions
fi
