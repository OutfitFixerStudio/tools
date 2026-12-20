# sourced: pm = rootless podman with this project's own storage on /srv (keeps / free; no containers.conf /
# storage.conf change). HM3_PODMAN_ROOT overrides. Docker hosts (the mirror host, GitHub runners) use docker instead.
HM3_PODMAN_ROOT=${HM3_PODMAN_ROOT:-/srv/work/containers/srv/archive}
HM3_PODMAN_RUNROOT=${HM3_PODMAN_RUNROOT:-${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/hm3-containers}
mkdir -p "$HM3_PODMAN_ROOT" "$HM3_PODMAN_RUNROOT"
pm() { podman --root "$HM3_PODMAN_ROOT" --runroot "$HM3_PODMAN_RUNROOT" "$@"; }
