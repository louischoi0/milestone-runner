#!/bin/bash
# The runner's kdbs store server (N1a): built from a v3.5.z tag, never from
# the dev tree the runner changes, on its own port and data directory.
#
#   scripts/store.sh build    clone the tag and build kds_server (Release)
#   scripts/store.sh start    start the server in the background
#   scripts/store.sh stop     stop it
#   scripts/store.sh status   print whether it runs
#
# On the host the store runs as the user unit milestone-runner-store.service
# (deploy/systemd/); this script is for development and the build.
#
# Environment (defaults in brackets):
#   KDBS_TAG          [v3.5.2]  - moving to a newer v3.5.z is the operator's act
#   KDBS_SRC          [$HOME/workspaces/ckdbs]  repository to clone the tag from
#   KDBS_BUILD_ROOT   [$HOME/bench-runs/orchestration]
#   RUNNER_DATA_DIR   [$HOME/bench-runs/orchestration/runtime]
#   RUNNER_STORE_PORT [15440]
set -eu

TAG="${KDBS_TAG:-v3.5.2}"
SRC="${KDBS_SRC:-$HOME/workspaces/ckdbs}"
BUILD_ROOT="${KDBS_BUILD_ROOT:-$HOME/bench-runs/orchestration}"
TREE="$BUILD_ROOT/kdbs-$TAG"
BIN="$TREE/build/kds_server"
DATA="${RUNNER_DATA_DIR:-$HOME/bench-runs/orchestration/runtime}/store"
PORT="${RUNNER_STORE_PORT:-15440}"
PIDFILE="$DATA/kds_server.pid"
CONF="$(cd "$(dirname "$0")/.." && pwd)/deploy/kds-store.conf"

case "$(df -T "$BUILD_ROOT" 2>/dev/null | awk 'NR==2{print $2}')" in
  tmpfs) echo "refusing: $BUILD_ROOT is tmpfs; put build trees on disk" >&2; exit 2 ;;
esac

running() { [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; }

case "${1:-}" in
  build)
    mkdir -p "$BUILD_ROOT"
    if [ ! -d "$TREE" ]; then
      git clone -q "$SRC" "$TREE"
      git -C "$TREE" -c advice.detachedHead=false checkout -q "$TAG"
    fi
    echo "building kds_server at $TAG ($(git -C "$TREE" rev-parse --short HEAD))"
    cmake -S "$TREE" -B "$TREE/build" -G Ninja -DCMAKE_BUILD_TYPE=Release >/dev/null
    cmake --build "$TREE/build" --target kds_server -j"$(nproc)"
    ;;
  start)
    if running; then echo "running (pid $(cat "$PIDFILE"))"; exit 0; fi
    [ -x "$BIN" ] || { echo "no $BIN; run: $0 build" >&2; exit 1; }
    mkdir -p "$DATA"
    nohup "$BIN" "$DATA/runner.db" --config "$CONF" --port "$PORT" --log-dir "$DATA" --log-file kds.log \
      >"$DATA/stdout.log" 2>&1 &
    echo $! > "$PIDFILE"
    i=0
    while [ $i -lt 50 ]; do
      if (exec 3<>"/dev/tcp/127.0.0.1/$PORT") 2>/dev/null; then break; fi
      running || { echo "kds_server exited:" >&2; tail -5 "$DATA/stdout.log" >&2; exit 1; }
      sleep 0.2; i=$((i+1))
    done
    echo "started kds_server $TAG on 127.0.0.1:$PORT (pid $(cat "$PIDFILE"), data $DATA)"
    ;;
  stop)
    if running; then
      kill "$(cat "$PIDFILE")"
      i=0; while running && [ $i -lt 50 ]; do sleep 0.2; i=$((i+1)); done
      running && { echo "still running after 10 s" >&2; exit 1; }
      rm -f "$PIDFILE"; echo "stopped"
    else
      echo "not running"
    fi
    ;;
  status)
    if running; then echo "running (pid $(cat "$PIDFILE"), port $PORT)"; else echo "not running"; exit 3; fi
    ;;
  *)
    echo "usage: $0 build|start|stop|status" >&2; exit 64 ;;
esac
