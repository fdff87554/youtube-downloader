#!/bin/bash
# Start the built image the way compose.yaml deploys it, so its read-only
# filesystem and limits are covered too, and check the page, the API and the
# bundled binaries. The image must be tagged smoke-test-app.
set -euo pipefail

# A project of its own, so that running this never stops a deployment that
# was started from the same checkout.
export COMPOSE_PROJECT_NAME=smoke-test

finish() {
	status=$?
	set +e # Clean up all the way and report the test's status, not ours.
	[ "$status" -eq 0 ] || docker compose logs
	docker compose down
	exit "$status"
}
trap finish EXIT

site="http://localhost:${PORT:-8080}"
export ALLOWED_ORIGINS="$site"

# --wait returns once the image's own HEALTHCHECK passes.
docker compose up --no-build --wait --wait-timeout 90
curl -fsS "$site/" | grep -F '<div id="app">'
curl -sS "$site/api/info?url=x" | grep -F '"invalid_url"'
# No pipes inside: sh would report the last command's status only.
docker compose exec -T app sh -ec \
	'yt-dlp --version; ffmpeg -version; deno eval "console.log(1)"'
