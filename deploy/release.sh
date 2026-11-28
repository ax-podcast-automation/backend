set -euo pipefail

root=$(cd "$1" && pwd)
release=$(cd "$2" && pwd)
state="$root/current-release"
previous=
if [[ -f "$state" ]]; then
    previous=$(<"$state")
fi

# Serialize releases on EC2 even if multiple operators issue a deploy.
exec 9>"$root/release.lock"
flock -n 9

compose() {
    local from=$1
    shift
    docker compose --project-name showcase-backend-prod \
        --env-file "$root/.env.prod" --env-file "$from/images.env" \
        --file "$from/docker-compose.prod.yml" "$@"
}

probe() {
    local from=$1 host
    host=$(compose "$from" exec -T backend printenv DJANGO_HEALTH_HOST) || return
    curl --fail --silent --show-error --max-time 10 --retry 4 --retry-connrefused \
        --resolve "$host:443:127.0.0.1" "https://$host/healthz/" >/dev/null
}

rollout() {
    local from=$1
    compose "$from" config --quiet &&
        compose "$from" pull backend worker &&
        compose "$from" up -d --wait --wait-timeout 180 mysql &&
        compose "$from" run --rm --no-deps backend python src/manage.py migrate --noinput &&
        compose "$from" run --rm --no-deps backend python src/manage.py collectstatic --noinput &&
        compose "$from" up -d --wait --wait-timeout 240 &&
        probe "$from"
}

if rollout "$release"; then
    printf '%s\n' "$release" > "$state.next"
    mv "$state.next" "$state"
else
    echo "Deployment failed." >&2
    if [[ -n "$previous" && "$previous" != "$release" ]]; then
        echo "Restoring the previous application images; database migrations remain applied." >&2
        compose "$previous" run --rm --no-deps backend python src/manage.py collectstatic --noinput &&
            compose "$previous" up -d --wait --wait-timeout 240 backend worker nginx &&
            probe "$previous" || echo "Previous application also failed its health check." >&2
    fi
    exit 1
fi
