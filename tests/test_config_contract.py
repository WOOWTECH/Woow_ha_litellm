"""Static contract of the add-on (DESIGN v3.2 §4, §5, §6, §7, §11, §12.2 test_config_contract)."""

import hashlib
import json
import re
import subprocess

import pytest
import yaml

from conftest import ADDON, REPO, ROOTFS, SHARE

CONFIG = yaml.safe_load((ADDON / "config.yaml").read_text())
DOCKERFILE = (ADDON / "Dockerfile").read_text()
LOCK = json.loads((ADDON / "upstream.lock.json").read_text())
PLUGIN_LOCK = json.loads((ADDON / "woow-plugin.lock.json").read_text())
S6 = ROOTFS / "etc/s6-overlay/s6-rc.d"
BUNDLE = ROOTFS / "etc/s6-overlay/user-bundles.d/user/contents.d"

ONESHOTS = {
    "init-woow-perms": "base",
    "init-woow-env": "init-woow-perms",
    "init-woow-secrets": "init-woow-env",
    "init-woow-supervisor": "init-woow-secrets",
    "init-postgres": "init-woow-supervisor",
    "init-db": "postgres",
}
LONGRUNS = {"postgres": "init-postgres", "litellm": "init-db", "nginx": "init-woow-supervisor", "woow-spendlogs-indexes": "litellm"}


def code_lines(path) -> str:
    return "\n".join(ln for ln in path.read_text().splitlines() if not ln.lstrip().startswith("#"))


def dockerfile_instructions() -> list[str]:
    joined = re.sub(r"\\\n", " ", DOCKERFILE)
    return [ln.strip() for ln in joined.splitlines() if ln.strip() and not ln.strip().startswith("#")]


# ── config.yaml (§5.5, §6, §11 S1) ───────────────────────────────────────────
def test_prebuilt_image_only():
    assert CONFIG["image"] == "ghcr.io/woowtech/woow-ha-litellm-{arch}"
    assert not (ADDON / "build.yaml").exists() and not (ADDON / "build.json").exists()
    assert re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", CONFIG["version"])


def test_version_everywhere():
    v = CONFIG["version"]
    assert json.loads((SHARE / "build-info.json").read_text())["addon_version"] == v
    assert re.search(rf"^## {re.escape(v)}\n", (ADDON / "CHANGELOG.md").read_text(), re.M)
    assert f"ARG BUILD_VERSION={v}" in DOCKERFILE


def test_identity_and_platform():
    assert CONFIG["slug"] == "woow-litellm" and CONFIG["name"] == "Woow LiteLLM"
    assert CONFIG["arch"] == ["amd64"]
    assert CONFIG["init"] is False
    assert CONFIG["homeassistant"] == "2026.5.0"
    assert CONFIG["stage"] == "experimental"


def test_least_privilege():
    for key in ("hassio_api", "homeassistant_api", "auth_api", "docker_api", "host_network"):
        assert CONFIG.get(key, False) is False, key
    assert CONFIG.get("apparmor", True) is True
    for key in ("full_access", "privileged", "devices", "host_pid", "host_ipc", "map", "hassio_role", "kernel_modules"):
        assert key not in CONFIG, key


def test_ingress_ports_webui_backup():
    assert CONFIG["ingress"] is True and CONFIG.get("ingress_port", 8099) == 8099 and CONFIG["ingress_stream"] is True
    assert CONFIG.get("panel_admin", True) is True and CONFIG["panel_title"] == "LiteLLM"
    assert CONFIG["ports"] == {"4000/tcp": None}
    assert set(CONFIG["ports_description"]) == {"4000/tcp"}
    assert "webui" not in CONFIG
    assert CONFIG["backup"] == "cold"
    assert CONFIG["backup_exclude"] == ["**/pre-upgrade-dumps"]
    assert "watchdog" not in CONFIG
    assert CONFIG["timeout"] == 120


def test_option_defaults():
    o = CONFIG["options"]
    assert o["spend_logs_retention"] == "30d"
    assert o["api_docs"] is False
    assert o["chatgpt_subscription"] is True
    assert o["ui_session_duration"] == "4h"
    assert o["log_level"] == "warning"
    assert o["env_vars"] == []
    assert "master_key" not in o and "ui_password" not in o
    assert set(o) <= set(CONFIG["schema"])
    assert json.loads((REPO / "tests/fixtures/options.default.json").read_text()) == o


def test_admin_session_choices_keep_the_hourly_contract():
    values = [f"{hour}h" for hour in range(1, 25)]
    assert CONFIG["schema"]["ui_session_duration"] == "list(" + "|".join(values) + ")"
    assert CONFIG["options"]["ui_session_duration"] == "4h"
    for lang, label in (("zh-Hant", "後台登入有效時間"), ("en", "Admin UI session length")):
        tr = yaml.safe_load((ADDON / f"translations/{lang}.yaml").read_text())
        field = tr["configuration"]["ui_session_duration"]
        assert field["name"] == label
        assert re.findall(r"[0-9]+h", field["description"]) == ["1h", "24h", "4h"]


@pytest.mark.parametrize("lang", ["en", "zh-Hant"])
def test_translations_cover_schema_and_ports(lang):
    tr = yaml.safe_load((ADDON / f"translations/{lang}.yaml").read_text())
    assert set(tr["configuration"]) == set(CONFIG["schema"])
    assert set(tr["network"]) == set(CONFIG["ports"])
    for key, entry in tr["configuration"].items():
        assert entry.get("name") and entry.get("description"), f"{lang}: {key}"
    for key in CONFIG["schema"]["env_vars"][0]:
        assert tr["configuration"]["env_vars"]["fields"][key]["name"]
        assert tr["configuration"]["env_vars"]["fields"][key]["description"]


# ── Dockerfile (§5.1, §5.2, §5.4, §7.6) ──────────────────────────────────────
def test_dockerfile_stages():
    froms = [ln for ln in dockerfile_instructions() if ln.startswith("FROM ")]
    # Owner decision 2026-10-09: private image straight on the upstream image (as the PaaS),
    # enterprise code kept; only the s6-overlay download stage besides it.
    assert froms == ["FROM scratch AS s6-overlay", "FROM ${LITELLM_IMAGE} AS runtime"]
    ins = dockerfile_instructions()
    assert ins.index("USER root") > ins.index("FROM ${LITELLM_IMAGE} AS runtime")
    assert not [ln for ln in ins if ln.startswith("USER ") and ln != "USER root"]
    assert re.search(r'ENTRYPOINT \["/init"\]\s*CMD \[\]\s*$', DOCKERFILE), "upstream CMD must be cleared"


def test_dockerfile_upstream_digest_matches_lock():
    ref = f"{LOCK['image']}:{LOCK['tag']}@{LOCK['index_digest']}"
    assert f"ARG LITELLM_IMAGE={ref}" in DOCKERFILE
    amd64 = LOCK["platforms"]["linux/amd64"]["manifest_digest"]
    assert f"io.woowtech.litellm.digest={amd64}" in DOCKERFILE
    assert f"io.woowtech.litellm.version={LOCK['litellm_version']}" in DOCKERFILE


def test_dockerfile_apk_from_public_wolfi_with_lock_pins():
    run = next(ln for ln in dockerfile_instructions() if ln.startswith("RUN ") and "apk add" in ln)
    apk = run[run.index("apk add"):].split("&&")[0]
    pins = re.findall(r"([A-Za-z0-9_.+-]+=[0-9][A-Za-z0-9_.+-]*-r[0-9]+)", apk)
    want = [f"{p['name']}={p['version']}" for p in LOCK["wolfi_apk"]["apk_add"]]
    assert pins == want
    assert len(want) == 38
    assert '--repositories-file /dev/null --repository "$WOLFI_REPOSITORY"' in apk
    assert f"ARG WOLFI_REPOSITORY={LOCK['wolfi_repository']}" in DOCKERFILE
    assert f"ARG WOLFI_SIGNING_PUB_SHA256={LOCK['wolfi_signing_key_sha256']}" in DOCKERFILE
    assert run.index("sha256sum -c") < run.index("apk add")


def test_dockerfile_s6_overlay_checksums_equal_lock():
    adds = [ln for ln in dockerfile_instructions() if ln.startswith("ADD ")]
    assert len(adds) == len(LOCK["s6_overlay"]["assets"]) == 2
    for asset in LOCK["s6_overlay"]["assets"]:
        assert any(f"--checksum=sha256:{asset['sha256']}" in ln and asset["url"] in ln for ln in adds), asset["name"]


def test_lock_cosign_key():
    pub = REPO / LOCK["cosign_pub"]["path"]
    assert hashlib.sha256(pub.read_bytes()).hexdigest() == LOCK["cosign_pub"]["sha256"]


def test_dockerfile_env_and_upstream_env_file():
    joined = re.sub(r"\\\n\s*", " ", DOCKERFILE)
    envs = " ".join(ln for ln in joined.splitlines() if ln.startswith("ENV "))
    for kv in ("CHECKPOINT_DISABLE=1", "S6_BEHAVIOUR_IF_STAGE2_FAILS=2", "S6_CMD_WAIT_FOR_SERVICES_MAXTIME=0",
               "S6_KILL_GRACETIME=10000"):
        assert kv in envs.split()
    # the services get the upstream Env from this file (s6 passes no container environment)
    shipped = [ln for ln in (SHARE / "upstream.env").read_text().splitlines() if ln and not ln.startswith("#")]
    assert shipped == LOCK["env"]


def test_dockerfile_accounts():
    assert "addgroup -S -g 70 postgres" in DOCKERFILE and "-u 70 -G postgres" in DOCKERFILE
    assert "addgroup -S -g 101 woow-nginx" in DOCKERFILE and "-u 101 -G woow-nginx" in DOCKERFILE
    nginx = (ROOTFS / "etc/nginx/nginx.conf").read_text()
    assert re.search(r"^user woow-nginx woow-nginx;", nginx, re.M)
    init = (ROOTFS / "usr/local/lib/woow-litellm/woow_init.py").read_text()
    assert "LITELLM_UID = 65534" in init and "POSTGRES_UID = 70" in init and "NGINX_UID = 101" in init
    assert 65534 not in (70, 101)


def test_labels():
    for label in ("org.opencontainers.image.vendor=WOOWTECH", "org.opencontainers.image.authors=WOOWTECH",
                  "org.opencontainers.image.url=https://github.com/WOOWTECH/Woow_ha_litellm",
                  "org.opencontainers.image.created=${BUILD_DATE}", "io.hass.type=addon", "io.hass.arch=${BUILD_ARCH}",
                  "io.hass.version=${BUILD_VERSION}", "org.opencontainers.image.revision=${BUILD_REF}"):
        assert label in DOCKERFILE
    src = PLUGIN_LOCK["source"]
    assert f"io.woowtech.woow-plugin.source={src['chart_version']}@{src['commit']}" in DOCKERFILE


def test_healthcheck_start_period_covers_boot():
    m = re.search(r"HEALTHCHECK --start-period=(\d+)m", DOCKERFILE)
    assert m
    start = int(m.group(1)) * 60_000
    import runpy
    service = runpy.run_path(str(ROOTFS / "usr/local/lib/woow-litellm/woow_service.py"))
    predump = service["STARTUP"][0][1] * 1000
    migrate = service["STARTUP"][1][1] * 1000
    assert predump == 600_000 and migrate == 1_500_000
    assert start >= 60_000 + predump + migrate + 300_000
    assert "/usr/local/bin/woow-healthcheck" in DOCKERFILE
    hc = code_lines(ROOTFS / "usr/local/bin/woow-healthcheck")
    assert "/health/liveliness" in hc and "/health " not in hc


# ── s6 services (§7.1) ────────────────────────────────────────────────────────
def test_services_enabled():
    names = {p.name for p in S6.iterdir()}
    assert names == set(ONESHOTS) | set(LONGRUNS)
    assert {p.name for p in BUNDLE.iterdir()} == names
    assert (ROOTFS / "etc/s6-overlay/user-bundles.d/user/type").read_text().strip() == "bundle"


@pytest.mark.parametrize("name,dep", list(ONESHOTS.items()) + list(LONGRUNS.items()))
def test_service_type_and_dependency(name, dep):
    kind = "oneshot" if name in ONESHOTS else "longrun"
    assert (S6 / name / "type").read_text().strip() == kind
    assert {p.name for p in (S6 / name / "dependencies.d").iterdir()} == {dep}


def test_with_contenv_only_where_designed():
    users = set()
    for svc in S6.iterdir():
        for f in ("up", "run", "finish"):
            p = svc / f
            if p.exists() and "with-contenv" in code_lines(p):
                users.add(svc.name)
    assert users == {"init-woow-env", "init-woow-supervisor"}
    for path in (ROOTFS / "usr/local/lib/woow-litellm").iterdir():
        if not path.is_file():
            continue
        assert "with-contenv" not in code_lines(path) or path.name == "woow_init.py"


def test_longrun_controls():
    assert (S6 / "postgres/down-signal").read_text().strip() == "SIGINT"
    assert int((S6 / "postgres/timeout-down").read_text()) == 60000
    assert int((S6 / "litellm/timeout-down").read_text()) == 30000
    for svc in ("postgres", "litellm"):
        if svc == "postgres":
            assert (S6 / svc / "notification-fd").read_text().strip() == "3"
        else:
            assert not (S6 / svc / "notification-fd").exists()
        assert (S6 / svc / "data/check").exists()
        assert "svc-finish" in (S6 / svc / "finish").read_text()
    # 5 failures: halt AND exit 125 (permanent failure), never `exec halt` alone: a crash loop
    # before the first readiness keeps stage 2 waiting on the s6-rc lock that stage 3 needs.
    finish = code_lines(ROOTFS / "usr/local/lib/woow-litellm/svc-finish")
    assert "/run/s6/basedir/bin/halt" in finish and "exec /run/s6/basedir/bin/halt" not in finish
    assert re.search(r"/run/s6/basedir/bin/halt[^\n]*\n\s*exit 125\n", finish)
    run = (ROOTFS / "usr/local/lib/woow-litellm/litellm-start").read_text()
    assert "--log_config /usr/share/woow-litellm/uvicorn-log.json" in run
    assert "s6-setuidgid nobody" in run and "/command/cd /app" in run
    assert "woow_chatgpt.py restore" in (ROOTFS / "usr/local/lib/woow-litellm/litellm-restore").read_text()


def test_executable_bits():
    for path in list((ROOTFS / "usr/local/lib/woow-litellm").iterdir()) + list((ROOTFS / "usr/local/bin").iterdir()):
        if not path.is_file() or path.name == "common.sh" or path.suffix == ".py":
            continue
        assert path.stat().st_mode & 0o111, f"{path} must be executable"
    for svc in S6.iterdir():
        for f in ("run", "finish", "data/check"):
            p = svc / f
            if p.exists():
                assert p.stat().st_mode & 0o111, f"{p} must be executable"


def test_uvicorn_log_config():
    cfg = json.loads((SHARE / "uvicorn-log.json").read_text())
    assert cfg["disable_existing_loggers"] is False
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        assert cfg["loggers"][name]["level"] == "WARNING"


def test_postgres_settings():
    conf = (SHARE / "postgresql.woow.conf").read_text()
    for line in ("listen_addresses = '127.0.0.1'", "max_connections = 30", "shared_buffers = 64MB", "jit = off",
                 "wal_level = minimal", "max_wal_senders = 0", "log_statement = 'none'"):
        assert line in conf
    hba = [ln.split() for ln in (SHARE / "pg_hba.conf").read_text().splitlines() if ln and not ln.startswith("#")]
    assert hba[0] == ["local", "all", "postgres", "peer"]
    assert hba[1] == ["host", "litellm", "litellm", "127.0.0.1/32", "scram-sha-256"]
    assert all(row[-1] == "reject" for row in hba[2:])


# ── Woow plugin copy (§5.9) ───────────────────────────────────────────────────
def test_plugin_copy_matches_lock():
    dest = REPO / PLUGIN_LOCK["destination"]
    # the shared set is decided by the woow release train manifest (woow-versions.yaml shared_files):
    # the plugin files plus every module they import
    assert set(PLUGIN_LOCK["files"]) == {
        "sitecustomize.py",
        "woow_chatgpt.py",
        "woow_chatgpt_plugin.py",
        "woow_ui_cookie_hardening.py",
        "woow_body_limit.py",
        "woow_usage_limit.py",
        "woow_reasoning.py",
        "woow_unpriced.py",
        "woow_upstream_errors.py",
        "woow_health_pricing.py",
        "woow_budget_count.py",
    }
    assert {p.name for p in dest.iterdir()} == set(PLUGIN_LOCK["files"])
    for name, want in PLUGIN_LOCK["files"].items():
        data = (dest / name).read_bytes()
        assert hashlib.sha256(data).hexdigest() == want["sha256"], name
        blob = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
        assert blob == want["git_blob"], name
    src = PLUGIN_LOCK["source"]
    assert re.fullmatch(r"[0-9a-f]{40}", src["commit"])
    assert src["path"] == "charts/litellm/files/" and src["repository"] == "woow-paas/woow-paas-charts"
    assert re.fullmatch(r"\d+\.\d+\.\d+", src["chart_version"])


def test_plugin_env_names_same_as_paas():
    init = (ROOTFS / "usr/local/lib/woow-litellm/woow_init.py").read_text()
    for name in ('"CHATGPT_TOKEN_DIR"', '"WOOW_CHATGPT_ENABLED"', '"WOOW_CHATGPT_DEFAULT_MODELS"', '"WOOW_PROXY_PORT"',
                 'CHATGPT_TOKEN_DIR_VALUE = "/run/woow-chatgpt"'):
        assert name in init


# ── workflow rules (§5.7, §12.1) ──────────────────────────────────────────────
def workflows():
    return sorted((REPO / ".github/workflows").glob("*.yml"))


def test_workflows_never_cache_push_or_upload_images():
    assert workflows()
    for wf in workflows():
        text = wf.read_text()
        assert isinstance(yaml.safe_load(text), dict), wf.name
        for bad in ("cache-to", "type=gha", "mode=max", "cache-from"):
            assert bad not in text, f"{wf.name}: {bad}"
        if wf.name == "ci.yml":
            assert "docker push" not in text and "--push" not in text and "push: true" not in text
            assert "upload-artifact" not in text
            assert "docker save" not in text
        if "docker/build-push-action" in text:
            assert "DOCKER_BUILD_RECORD_UPLOAD: false" in text and "DOCKER_BUILD_SUMMARY: false" in text


def test_actions_pinned_by_sha():
    for wf in workflows():
        for ref in re.findall(r"uses:\s*([^\s#]+)", wf.read_text()):
            assert re.search(r"@[0-9a-f]{40}$", ref), f"{wf.name}: {ref} is not pinned to a commit"


def test_shell_scripts_parse():
    for path in list((ROOTFS / "usr/local/lib/woow-litellm").iterdir()) + list(S6.glob("*/run")) + list(
        S6.glob("*/finish")) + list(S6.glob("*/data/check")) + list((REPO / "tools").glob("*.sh")):
        if not path.is_file() or path.suffix == ".py" or path.name == "woow-init":
            continue
        subprocess.run(["sh", "-n", str(path)], check=True)
