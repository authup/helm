#!/usr/bin/env python3
"""Assert the Authup runtime contract (through beta.79) against rendered manifests."""

import subprocess
import sys
import tempfile
from pathlib import Path

import yaml


chart = Path(sys.argv[1] if len(sys.argv) > 1 else "charts/authup")
case = sys.argv[2] if len(sys.argv) > 2 else "all"
app_version = yaml.safe_load((chart / "Chart.yaml").read_text())["appVersion"]


def render_result(values=None, *args):
    command = ["helm", "template", "test", str(chart)]
    if isinstance(values, (str, Path)):
        return subprocess.run(
            [*command, "-f", str(values), *args],
            capture_output=True,
            text=True,
        )
    elif values is not None:
        with tempfile.NamedTemporaryFile("w", suffix=".yaml") as handle:
            yaml.safe_dump(values, handle)
            handle.flush()
            return subprocess.run(
                [*command, "-f", handle.name, *args],
                capture_output=True,
                text=True,
            )
    return subprocess.run(
        [*command, *args],
        capture_output=True,
        text=True,
    )


def render(values=None, *args):
    result = render_result(values, *args)
    result.check_returncode()
    return [document for document in yaml.safe_load_all(result.stdout) if document]


def render_fails(values, message):
    result = render_result(values)
    assert result.returncode != 0, f"expected render failure containing {message!r}"
    assert message in result.stderr, result.stderr


def one(documents, kind, component, suffix=None):
    matches = [
        document for document in documents
        if document.get("kind") == kind
        and document.get("metadata", {}).get("labels", {}).get(
            "app.kubernetes.io/component"
        ) == component
        and (suffix is None or document["metadata"]["name"].endswith(suffix))
    ]
    assert len(matches) == 1, (
        f"expected one {kind} for component {component!r}, got "
        f"{[item['metadata']['name'] for item in matches]}"
    )
    return matches[0]


def container(workload):
    return workload["spec"]["template"]["spec"]["containers"][0]


def container_mounts(workload):
    return {
        mount["name"]: (mount["mountPath"], mount.get("subPath"))
        for mount in container(workload).get("volumeMounts", [])
    }


def env_value(workload_container, name):
    for entry in workload_container.get("env", []):
        if entry["name"] == name:
            return entry.get("value")
    return None


def env_config(workload, documents):
    reference = container(workload)["envFrom"][0]["configMapRef"]["name"]
    matches = [
        document for document in documents
        if document.get("kind") == "ConfigMap"
        and document["metadata"]["name"] == reference
    ]
    assert len(matches) == 1, f"missing env ConfigMap {reference}"
    return matches[0]["data"]


def effective_env(workload, documents):
    values = {}
    for source in container(workload).get("envFrom", []):
        reference = source.get("configMapRef")
        if reference:
            matches = [
                document for document in documents
                if document.get("kind") == "ConfigMap"
                and document["metadata"]["name"] == reference["name"]
            ]
            if matches:
                values.update(matches[0].get("data", {}))
    for entry in container(workload).get("env", []):
        values[entry["name"]] = entry.get("value", "<valueFrom>")
    return values


def component_deployments(documents):
    return {
        document["metadata"]["labels"]["app.kubernetes.io/component"]: document
        for document in documents
        if document.get("kind") == "Deployment"
        and document.get("metadata", {}).get("labels", {}).get(
            "app.kubernetes.io/component"
        )
    }


def ingress_paths(ingress):
    return ingress["spec"]["rules"][0]["http"]["paths"]


def exact_backend(ingress, path):
    matches = [item for item in ingress_paths(ingress) if item["path"] == path]
    assert len(matches) == 1, f"expected one ingress path {path}, got {matches}"
    assert matches[0]["pathType"] == "Exact"
    return matches[0]["backend"]["service"]["name"]


def peer_components(policy, direction):
    components = set()
    peer_key = "from" if direction == "ingress" else "to"
    for rule in policy["spec"].get(direction, []):
        for peer in rule.get(peer_key, []):
            component = peer.get("podSelector", {}).get("matchLabels", {}).get(
                "app.kubernetes.io/component"
            )
            if component:
                components.add(component)
    return components


def check_base():
    documents = render()
    deployments = component_deployments(documents)
    assert not ({"auth-console", "admin-console", "account-console"} & set(deployments))
    server = one(documents, "Deployment", "server")
    assert container(server)["args"] == ["start"]
    assert env_value(container(server), "WORKER_ENABLED") == "false"
    assert env_value(container(server), "MIGRATION_ENABLED") is None
    assert server["metadata"]["labels"]["app.kubernetes.io/version"] == app_version
    server_container = container(server)
    assert server_container["startupProbe"]["httpGet"] == {"path": "/livez", "port": "http"}
    assert server_container["livenessProbe"]["httpGet"] == {"path": "/livez", "port": "http"}
    assert server_container["readinessProbe"]["httpGet"] == {"path": "/readyz", "port": "http"}
    assert effective_env(server, documents)["SHUTDOWN_DELAY"] == "5"
    assert server["spec"]["template"]["spec"]["terminationGracePeriodSeconds"] > 5

    worker = container(one(documents, "Deployment", "worker"))
    assert worker["args"] == ["start", "worker"]
    assert env_value(worker, "WORKER_ENABLED") == "true"
    assert env_value(worker, "WORKER_PORT") == "3000"
    assert worker["ports"] == [{"name": "http", "containerPort": 3000, "protocol": "TCP"}]
    assert worker["readinessProbe"]["httpGet"] == {"path": "/readyz", "port": "http"}
    assert worker["readinessProbe"]["periodSeconds"] == 30
    # /livez fails only for a hung sweep, never for a database outage, so it
    # is safe for liveness; /readyz is not and must stay readiness-only.
    assert worker["startupProbe"]["httpGet"] == {"path": "/livez", "port": "http"}
    assert worker["livenessProbe"]["httpGet"] == {"path": "/livez", "port": "http"}
    assert not any(
        doc["kind"] == "Service"
        and doc["metadata"]["labels"].get("app.kubernetes.io/component") == "worker"
        for doc in documents
    )

    disabled = render({"worker": {"enabled": False}})
    assert "worker" not in component_deployments(disabled)
    assert env_value(container(one(disabled, "Deployment", "server")), "WORKER_ENABLED") is None

    for values in (
        {"worker": {"readinessProbe": {"enabled": False}}},
        {"diagnosticMode": {"enabled": True}},
        {"diagnosticMode": {"enabled": True}, "worker": {
            "customReadinessProbe": {"exec": {"command": ["true"]}},
        }},
    ):
        worker = container(one(render(values), "Deployment", "worker"))
        assert "readinessProbe" not in worker

    for values in (
        {"diagnosticMode": {"enabled": True}},
        {"worker": {"startupProbe": {"enabled": False}, "livenessProbe": {"enabled": False}}},
    ):
        worker = container(one(render(values), "Deployment", "worker"))
        assert not ({"startupProbe", "livenessProbe"} & set(worker))

    drained = render({"server": {"shutdownDelay": 12, "terminationGracePeriodSeconds": 45}})
    assert effective_env(one(drained, "Deployment", "server"), drained)["SHUTDOWN_DELAY"] == "12"

    custom = render({"worker": {
        "containerPorts": {"http": 3005},
        "readinessProbe": {"periodSeconds": 15},
    }})
    worker = container(one(custom, "Deployment", "worker"))
    assert env_value(worker, "WORKER_PORT") == "3005"
    assert worker["ports"][0]["containerPort"] == 3005
    assert worker["readinessProbe"]["httpGet"]["port"] == "http"
    assert worker["readinessProbe"]["periodSeconds"] == 15

    custom = render({"worker": {
        "readinessProbe": {"enabled": False},
        "customReadinessProbe": {"exec": {"command": ["{{ .Release.Name }}"]}},
    }})
    worker = container(one(custom, "Deployment", "worker"))
    assert worker["readinessProbe"] == {"exec": {"command": ["test"]}}

    configured_values = {
        "server": {
            "configuration": "core:\n  trustProxy: '1'\n",
            "provisioning": {
                "enabled": True,
                "files": {"realms.yaml": "[]\n"},
            },
        }
    }
    configured = render(configured_values)
    configuration = one(
        configured, "ConfigMap", "server", suffix="-configuration"
    )
    assert set(configuration["data"]) == {"authup.yml"}
    server = one(configured, "Deployment", "server")
    mounts = container_mounts(server)
    assert mounts["configuration"] == ("/etc/authup/authup.yml", "authup.yml")
    assert mounts["provisioning"][0] == "/etc/authup/provisioning"
    assert mounts["logs"][0] == "/var/log/authup"
    environment = env_config(server, configured)
    assert environment["PROVISIONING_DIRECTORY_PATH"] == "/etc/authup/provisioning"
    assert environment["LOG_DIRECTORY_PATH"] == "/var/log/authup"
    assert "WRITABLE_DIRECTORY_PATH" not in environment

    migration_values = {
        "server": {
            "configuration": "core:\n  trustProxy: '1'\n",
            "provisioning": {
                "enabled": True,
                "files": {"realms.yaml": "[]\n"},
            },
            "extraEnvVarsCM": "server-only-env",
            "extraEnvVarsSecret": "server-only-secret",
            "extraEnvVars": [{"name": "SERVER_ONLY", "value": "true"}],
            "extraVolumeMounts": [
                {"name": "server-only", "mountPath": "/server-only"}
            ],
            "extraVolumes": [
                {"name": "server-only", "configMap": {"name": "server-only"}}
            ],
            "migration": {"enabled": True},
        }
    }
    migration_documents = render(migration_values)
    migration = one(migration_documents, "Job", "migration")
    assert container(migration)["args"] == ["migration", "run"]
    migration_mounts = container_mounts(migration)
    assert migration_mounts["configuration"] == (
        "/etc/authup/authup.yml",
        "authup.yml",
    )
    assert migration_mounts["logs"][0] == "/var/log/authup"
    assert set(migration_mounts) == {"configuration", "logs", "tmp"}
    assert "envFrom" not in container(migration)
    migration_env = effective_env(migration, migration_documents)
    assert "PROVISIONING_DIRECTORY_PATH" not in migration_env
    assert "SERVER_ONLY" not in migration_env
    assert {
        volume["name"] for volume in migration["spec"]["template"]["spec"]["volumes"]
    } == {"configuration", "logs", "tmp"}
    migration_upgrade = render(migration_values, "--is-upgrade")
    migration_server = one(migration_upgrade, "Deployment", "server")
    assert effective_env(migration_server, migration_upgrade)["MIGRATION_ENABLED"] == "false"
    argocd_install = render(migration_values, "--set", "useHelmHooks=false")
    argocd_server = one(argocd_install, "Deployment", "server")
    assert effective_env(argocd_server, argocd_install)["MIGRATION_ENABLED"] == "false"


def check_split():
    documents = render(chart / "ci" / "split-values.yaml")
    deployments = component_deployments(documents)
    expected = {
        "server": ["start", "core"],
        "auth-console": ["start", "console", "auth"],
        "admin-console": ["start", "console", "admin"],
        "account-console": ["start", "console", "account"],
    }
    assert {
        component: container(deployments[component])["args"]
        for component in expected
    } == expected

    expected_ports = {
        "auth-console": 3020,
        "admin-console": 3021,
        "account-console": 3022,
    }
    for component, port in expected_ports.items():
        ports = container(deployments[component])["ports"]
        assert ports == [{"name": "http", "containerPort": port, "protocol": "TCP"}]
        environment = effective_env(deployments[component], documents)
        assert environment["PUBLIC_URL"] == "https://auth.example.com"
        assert environment["INTERNAL_URL"] == "http://test-authup-server:3000"
        assert not (
            {"DB_PASSWORD", "REDIS", "SMTP", "USER_ADMIN_PASSWORD", "CLIENT_SYSTEM_SECRET"}
            & set(environment)
        )
        assert environment["SHUTDOWN_DELAY"] == "5"
        console_container = container(deployments[component])
        assert console_container["startupProbe"]["httpGet"] == {"path": "/livez", "port": "http"}
        assert console_container["livenessProbe"]["httpGet"] == {"path": "/livez", "port": "http"}
        assert console_container["readinessProbe"]["httpGet"] == {"path": "/readyz", "port": "http"}

    worker = one(documents, "Deployment", "worker")
    worker_container = container(worker)
    assert worker_container["args"] == ["start", "worker"]
    assert worker_container["ports"] == [{"name": "http", "containerPort": 3000, "protocol": "TCP"}]
    assert worker_container["readinessProbe"]["httpGet"] == {"path": "/readyz", "port": "http"}
    assert worker_container["livenessProbe"]["httpGet"] == {"path": "/livez", "port": "http"}
    worker_env = effective_env(worker, documents)
    assert worker_env["WORKER_ENABLED"] == "true"
    assert effective_env(deployments["server"], documents)["WORKER_ENABLED"] == "false"
    assert "DB_PASSWORD" in worker_env
    assert "REDIS" in worker_env
    assert "SMTP" not in worker_env
    assert "USER_ADMIN_PASSWORD" not in worker_env
    assert "CLIENT_SYSTEM_SECRET" not in worker_env
    assert "MIGRATION_ENABLED" not in worker_env

    trusted = render(
        chart / "ci" / "split-values.yaml",
        "--set",
        "server.trustedOrigins={https://app.example.com}",
    )
    for component in ("auth-console", "admin-console", "account-console"):
        console = one(trusted, "Deployment", component)
        assert effective_env(console, trusted)["TRUSTED_ORIGINS"] == "https://app.example.com"
    upgrade = render(chart / "ci" / "split-values.yaml", "--is-upgrade")
    upgrade_server = one(upgrade, "Deployment", "server")
    assert "MIGRATION_ENABLED" not in effective_env(upgrade_server, upgrade)
    assert "MIGRATION_ENABLED" not in effective_env(deployments["server"], documents)

    rendered = render_result(chart / "ci" / "split-values.yaml").stdout
    for retired in (
        "server/core",
        "client/admin-console",
        "NUXT_",
        "WRITABLE_DIRECTORY_PATH",
        "/var/lib/authup",
        "authup.server.core.conf",
    ):
        assert retired not in rendered, f"retired runtime contract remains: {retired}"


def check_routing():
    documents = render(chart / "ci" / "split-values.yaml")
    for component, name in (
        ("auth-console", "auth"),
        ("admin-console", "admin"),
        ("account-console", "account"),
    ):
        ingress = one(documents, "Ingress", component)
        annotations = ingress["metadata"]["annotations"]
        assert annotations["nginx.ingress.kubernetes.io/use-regex"] == "true"
        assert annotations["nginx.ingress.kubernetes.io/rewrite-target"] == "/$2"
        assert ingress_paths(ingress)[0]["path"] == f"/console/{name}(/|$)(.*)"
        assert ingress_paths(ingress)[0]["pathType"] == "ImplementationSpecific"

    server_ingress = one(documents, "Ingress", "server")
    for path in (
        "/console/admin/login/start",
        "/console/admin/callback",
        "/console/account/login/start",
        "/console/account/callback",
    ):
        assert exact_backend(server_ingress, path) == "test-authup-server"

    # Everything outside /console belongs to the API set: the hosted page GETs
    # that redirect into the auth console (/authorize, /device, ...) and the
    # endpoints behind them (/token, /device_authorization). They ride the
    # catch-all, which therefore has to stay last and stay on the server.
    catch_all = ingress_paths(server_ingress)[-1]
    assert catch_all["path"] == "/"
    assert catch_all["pathType"] == "Prefix"
    assert catch_all["backend"]["service"]["name"] == "test-authup-server"

    route_values = {
        "server": {
            "publicUrl": "https://auth.example.com",
            "splitConsoles": True,
            "route": {"enabled": True, "parentRefs": [{"name": "gateway"}]},
        },
        "authConsole": {"route": {"enabled": True}},
        "adminConsole": {"route": {"enabled": True}},
        "accountConsole": {"route": {"enabled": True}},
    }
    routes = render(route_values)
    for component, name in (
        ("auth-console", "auth"),
        ("admin-console", "admin"),
        ("account-console", "account"),
    ):
        route = one(routes, "HTTPRoute", component)
        rule = route["spec"]["rules"][0]
        assert rule["matches"] == [
            {"path": {"type": "PathPrefix", "value": f"/console/{name}"}}
        ]
        assert rule["filters"] == [
            {
                "type": "URLRewrite",
                "urlRewrite": {
                    "path": {
                        "type": "ReplacePrefixMatch",
                        "replacePrefixMatch": "/",
                    }
                },
            }
        ]

    server_route = one(routes, "HTTPRoute", "server")
    rules = server_route["spec"]["rules"]
    expected_paths = [
        "/console/admin/login/start",
        "/console/admin/callback",
        "/console/account/login/start",
        "/console/account/callback",
    ]
    assert [rule["matches"][0]["path"]["value"] for rule in rules[:4]] == expected_paths
    assert all(rule["matches"][0]["path"]["type"] == "Exact" for rule in rules[:4])

    # Same catch-all rule for Gateway API: a rule with no matches, last, on the
    # API Service. The auth console prefix above covers /console/auth/device,
    # the page the API redirects /device to.
    catch_all_rule = rules[-1]
    assert "matches" not in catch_all_rule
    assert [ref["name"] for ref in catch_all_rule["backendRefs"]] == [
        "test-authup-server"
    ]


def check_policy():
    documents = render(chart / "ci" / "split-values.yaml")
    migration = one(documents, "NetworkPolicy", "migration")
    assert migration["spec"]["podSelector"]["matchLabels"][
        "app.kubernetes.io/component"
    ] == "migration"
    annotations = migration["metadata"]["annotations"]
    assert annotations["helm.sh/hook"] == "pre-upgrade"
    assert annotations["helm.sh/hook-weight"] == "-5"
    assert annotations["helm.sh/hook-delete-policy"] == "before-hook-creation"
    assert migration["spec"]["policyTypes"] == ["Egress"]

    worker = one(documents, "NetworkPolicy", "worker")
    assert worker["spec"]["policyTypes"] == ["Egress"]

    for component in ("auth-console", "admin-console", "account-console"):
        policy = one(documents, "NetworkPolicy", component)
        assert peer_components(policy, "egress") == {"server"}

    server = one(documents, "NetworkPolicy", "server")
    assert {
        "auth-console",
        "admin-console",
        "account-console",
    } <= peer_components(server, "ingress")
    ingress_peers = server["spec"]["ingress"][0]["from"]
    assert not any(peer.get("podSelector") == {} for peer in ingress_peers)
    assert any(
        peer.get("namespaceSelector", {}).get("matchLabels", {}).get(
            "kubernetes.io/metadata.name"
        ) == "ingress-nginx"
        for peer in ingress_peers
    )

    argocd_documents = render(
        chart / "ci" / "split-values.yaml",
        "--set",
        "useHelmHooks=false",
    )
    argocd = one(argocd_documents, "NetworkPolicy", "migration")
    annotations = argocd["metadata"]["annotations"]
    assert annotations["argocd.argoproj.io/hook"] == "Sync"
    assert annotations["argocd.argoproj.io/sync-wave"] == "-5"
    assert "helm.sh/hook" not in annotations

    # Regression guard for #30: under useHelmHooks=false the migration Job must not be
    # a PreSync hook (it would then run before the built-in database exists on the first
    # sync and deadlock the app). It runs as a Sync-phase hook, ordered after the database
    # and the hook-scoped config by sync-wave, and still ahead of the server Deployment's
    # implicit wave 0.
    wave_documents = render(
        chart / "ci" / "valkey-values.yaml",
        "--set",
        "useHelmHooks=false",
        "--set",
        "server.networkPolicy.enabled=true",
    )

    # The migration Job's pod spec always references the ServiceAccount (via
    # serviceAccountName) and the built-in database. Both must be healthy before
    # the Job's wave, or ArgoCD hangs on a pod-admission failure that never
    # counts toward the Job's backoffLimit (a silent deadlock, not a fast one).
    db_wave = None
    for kind, component in (
        ("Secret", "postgresql"),
        ("StatefulSet", "postgresql"),
        ("Service", "postgresql"),
        ("ServiceAccount", None),
    ):
        resource = one(wave_documents, kind, component)
        resource_annotations = resource["metadata"]["annotations"]
        assert "argocd.argoproj.io/hook" not in resource_annotations
        wave = int(resource_annotations["argocd.argoproj.io/sync-wave"])
        assert db_wave is None or wave == db_wave
        db_wave = wave

    configmap = one(wave_documents, "ConfigMap", "migration")
    configmap_annotations = configmap["metadata"]["annotations"]
    assert configmap_annotations["argocd.argoproj.io/hook"] == "Sync"
    cm_wave = int(configmap_annotations["argocd.argoproj.io/sync-wave"])

    wave_netpol = one(wave_documents, "NetworkPolicy", "migration")
    wave_netpol_annotations = wave_netpol["metadata"]["annotations"]
    assert wave_netpol_annotations["argocd.argoproj.io/hook"] == "Sync"
    assert int(wave_netpol_annotations["argocd.argoproj.io/sync-wave"]) == cm_wave

    job = one(wave_documents, "Job", "migration")
    job_annotations = job["metadata"]["annotations"]
    assert job_annotations["argocd.argoproj.io/hook"] == "Sync"
    assert "helm.sh/hook" not in job_annotations
    job_wave = int(job_annotations["argocd.argoproj.io/sync-wave"])

    assert db_wave < cm_wave < job_wave < 0, (
        f"expected db wave < config wave < job wave < 0, got "
        f"{db_wave}, {cm_wave}, {job_wave}"
    )

    wave_server = one(wave_documents, "Deployment", "server")
    assert "argocd.argoproj.io/sync-wave" not in (
        wave_server["metadata"].get("annotations") or {}
    )

    # MySQL gets the same wave treatment as the postgresql fixture above.
    mysql_documents = render(
        chart / "ci" / "mysql-values.yaml",
        "--set",
        "useHelmHooks=false",
        "--set",
        "server.migration.enabled=true",
    )
    mysql_job_wave = int(
        one(mysql_documents, "Job", "migration")["metadata"]["annotations"][
            "argocd.argoproj.io/sync-wave"
        ]
    )
    for kind in ("Secret", "StatefulSet", "Service"):
        resource_annotations = one(mysql_documents, kind, "mysql")["metadata"]["annotations"]
        assert "argocd.argoproj.io/hook" not in resource_annotations
        assert int(resource_annotations["argocd.argoproj.io/sync-wave"]) < mysql_job_wave

    # beta.79: the driver refuses RSA key retrieval without TLS unless told to.
    key_retrieval = '{"allowPublicKeyRetrieval":true}'
    for workload in (
        one(mysql_documents, "Deployment", "server"),
        one(mysql_documents, "Deployment", "worker"),
        one(mysql_documents, "Job", "migration"),
    ):
        assert effective_env(workload, mysql_documents)["DB_DRIVER_EXTRA"] == key_retrieval
    mysql_values = {"postgresql": {"enabled": False}, "mysql": {"enabled": True}}
    for values, expected in (
        ({}, None),
        (
            {
                "postgresql": {"enabled": False},
                "database": {"type": "mysql"},
                "externalDatabase": {"host": "mysql.example.com", "password": "x"},
            },
            None,
        ),
        (mysql_values | {"server": {"config": {"DB_DRIVER_EXTRA": "{}"}}}, "{}"),
    ):
        documents = render(values)
        server = one(documents, "Deployment", "server")
        assert effective_env(server, documents).get("DB_DRIVER_EXTRA") == expected

    # Plain Helm (useHelmHooks=true, the default) must render no ArgoCD annotations on
    # the built-in database at all.
    helm_wave_documents = render(chart / "ci" / "valkey-values.yaml")
    helm_db_statefulset = one(helm_wave_documents, "StatefulSet", "postgresql")
    assert "argocd.argoproj.io/sync-wave" not in (
        helm_db_statefulset["metadata"].get("annotations") or {}
    )

    # The Job's other two possible Secret inputs (external database with an inline
    # password, and the auth Secret when secretsEncryptionKey is set inline) also
    # need to precede it, even with no built-in database at all.
    externaldb_documents = render(
        {
            "postgresql": {"enabled": False},
            "externalDatabase": {"host": "db.example.com", "password": "pw"},
            "server": {"migration": {"enabled": True}},
            "useHelmHooks": False,
        }
    )
    externaldb_secret = one(externaldb_documents, "Secret", None, suffix="-externaldb")
    assert int(
        externaldb_secret["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"]
    ) < int(
        one(externaldb_documents, "Job", "migration")["metadata"]["annotations"][
            "argocd.argoproj.io/sync-wave"
        ]
    )

    kek_documents = render(
        chart / "ci" / "valkey-values.yaml",
        "--set",
        "useHelmHooks=false",
        "--set",
        "auth.secretsEncryptionKeyEnabled=true",
        "--set",
        "auth.secretsEncryptionKey=abcdefgh12345678",
    )
    kek_secret = one(kek_documents, "Secret", None)
    assert int(kek_secret["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"]) < int(
        one(kek_documents, "Job", "migration")["metadata"]["annotations"][
            "argocd.argoproj.io/sync-wave"
        ]
    )


def check_validations():
    render(
        {
            "server": {
                "splitConsoles": True,
                "ingress": {"enabled": True, "hostname": "auth.example.com"},
            },
            "authConsole": {"ingress": {"enabled": True}},
            "adminConsole": {"ingress": {"enabled": True}},
            "accountConsole": {"ingress": {"enabled": True}},
        }
    )
    render_fails(
        {"server": {"features": {"accountConsole": False}}},
        "server.features.accountConsole moved to accountConsole.enabled",
    )
    render_fails(
        {"server": {"config": {"WRITABLE_DIRECTORY_PATH": "/x"}}},
        "server.config.WRITABLE_DIRECTORY_PATH is retired",
    )
    render_fails(
        {"server": {"splitConsoles": True}},
        "server.splitConsoles requires server.publicUrl or an enabled server.ingress",
    )
    render_fails(
        {
            "server": {
                "publicUrl": "https://auth.example.com",
                "splitConsoles": True,
            },
            "authConsole": {"config": {"PUBLIC_URL": "https://x.example.com"}},
        },
        "authConsole.config.PUBLIC_URL collides with a first-class chart value",
    )
    render_fails(
        {"server": {"networkPolicy": {"enabled": True, "allowExternal": False}}},
        "server.networkPolicy.allowExternal=false needs an ingress source",
    )
    extra_only = render(
        {
            "server": {
                "networkPolicy": {
                    "enabled": True,
                    "allowExternal": False,
                    "extraIngress": [{"from": [{"namespaceSelector": {"matchLabels": {"team": "ingress"}}}]}],
                }
            }
        }
    )
    policy = one(extra_only, "NetworkPolicy", "server")
    assert policy["spec"]["ingress"] == [{"from": [{"namespaceSelector": {"matchLabels": {"team": "ingress"}}}]}]
    render(
        chart / "ci" / "split-values.yaml",
        "--set",
        "authConsole.ingress.annotations=null",
    )
    render_fails(
        {
            "server": {
                "publicUrl": "https://auth.example.com",
                "splitConsoles": True,
            },
            "adminConsole": {
                "ingress": {"enabled": True, "hostname": "auth.example.com"}
            },
        },
        "split console Ingress requires server.ingress.enabled=true",
    )
    render_fails(
        {
            "server": {
                "publicUrl": "https://auth.example.com",
                "splitConsoles": True,
            },
            "adminConsole": {"route": {"enabled": True}},
        },
        "split console HTTPRoute requires server.route.enabled=true",
    )
    for component in ("authConsole", "adminConsole", "accountConsole"):
        render_fails(
            {
                "server": {
                    "splitConsoles": True,
                    "ingress": {
                        "enabled": True,
                        "hostname": "auth.example.com",
                    },
                },
                component: {
                    "ingress": {
                        "enabled": True,
                        "hostname": "other.example.com",
                    }
                },
            },
            f"{component}.ingress.hostname must match server.ingress.hostname",
        )
        render_fails(
            {
                "server": {
                    "publicUrl": "https://auth.example.com",
                    "splitConsoles": True,
                    "route": {"enabled": True},
                },
                component: {
                    "route": {
                        "enabled": True,
                        "hostnames": ["other.example.com"],
                    }
                },
            },
            f"{component}.route.hostnames must match server.publicUrl",
        )
    render_fails(
        {
            "server": {
                "publicUrl": "https://auth.example.com",
                "splitConsoles": True,
                "route": {
                    "enabled": True,
                    "hostnames": ["other.example.com"],
                },
            },
            "authConsole": {"route": {"enabled": True}},
        },
        "server.route.hostnames must match server.publicUrl",
    )
    render(
        {
            "server": {
                "publicUrl": "https://auth.example.com",
                "splitConsoles": True,
                "ingress": {"hostname": '{{ fail "inactive ingress" }}'},
                "route": {"enabled": True},
            },
            "authConsole": {"route": {"enabled": True}},
        }
    )
    for server in (
        {"splitConsoles": True, "publicUrl": "https://auth.example.com/prefix"},
        {
            "splitConsoles": True,
            "ingress": {
                "enabled": True,
                "hostname": "auth.example.com",
                "path": "/prefix",
            },
        },
    ):
        render_fails(
            {"server": server},
            "server.splitConsoles requires server.publicUrl at the origin root",
        )
    render_fails(
        {"server": {"enabled": False, "splitConsoles": True}},
        "server.splitConsoles requires server.enabled=true",
    )
    render_fails(
        {"server": {"splitConsoles": True}, "authConsole": {"enabled": False}},
        "server.splitConsoles requires authConsole.enabled=true",
    )
    render_fails(
        {"server": {"enabled": False}, "worker": {"enabled": True}},
        "worker.enabled requires server.enabled=true",
    )
    for component in ("authConsole", "adminConsole", "accountConsole"):
        render_fails(
            {component: {"enabled": False, "route": {"enabled": "invalid"}}},
            f"{component}.route.enabled must be true or false",
        )
    for probe in (
        {"periodSeconds": 15},
        {"httpGet": {"path": "/", "port": "http"}, "exec": {"command": ["true"]}},
        {"httpGet": None, "periodSeconds": 15},
    ):
        for key in ("customReadinessProbe", "customStartupProbe", "customLivenessProbe"):
            render_fails({"worker": {key: probe}}, key)
    for handler, settings in (
        ("httpGet", {"path": "/", "port": "http"}),
        ("tcpSocket", {"port": "http"}),
        ("exec", {"command": ["true"]}),
        ("grpc", {"port": 3000}),
    ):
        probe = {handler: settings, "periodSeconds": 15}
        for key, field in (
            ("customReadinessProbe", "readinessProbe"),
            ("customStartupProbe", "startupProbe"),
            ("customLivenessProbe", "livenessProbe"),
        ):
            worker = one(render({"worker": {key: probe}}), "Deployment", "worker")
            assert container(worker)[field] == probe
    for component in ("server", "authConsole", "adminConsole", "accountConsole"):
        render_fails(
            {component: {"shutdownDelay": 30, "terminationGracePeriodSeconds": 30}},
            f"{component}.shutdownDelay (30) must be lower than {component}.terminationGracePeriodSeconds (30)",
        )
    render_fails({"server": {"shutdownDelay": -1}}, "shutdownDelay")
    render_fails(
        {"server": {"config": {"SHUTDOWN_DELAY": "1"}}},
        "server.config.SHUTDOWN_DELAY collides with a first-class chart value",
    )
    for port in (0, 65536, "invalid", None):
        render_fails({"worker": {"containerPorts": {"http": port}}}, "http")
    for name in ("ADMIN_CONSOLE_ENABLED", "WORKER_ENABLED", "WORKER_PORT", "MIGRATION_ENABLED"):
        render_fails(
            {"server": {"config": {name: "false"}}},
            f"server.config.{name} collides with a first-class chart value",
        )
    render_fails(
        {
            "useHelmHooks": False,
            "commonAnnotations": {"argocd.argoproj.io/sync-wave": "5"},
        },
        "commonAnnotations must not set argocd.argoproj.io/sync-wave",
    )
    render_fails(
        {
            "useHelmHooks": False,
            "serviceAccount": {"annotations": {"argocd.argoproj.io/sync-wave": "5"}},
        },
        "serviceAccount.annotations must not set argocd.argoproj.io/sync-wave",
    )


checks = {
    "base": check_base,
    "split": check_split,
    "routing": check_routing,
    "policy": check_policy,
    "validations": check_validations,
    "all": lambda: (
        check_base(),
        check_split(),
        check_routing(),
        check_policy(),
        check_validations(),
    ),
}

if case not in checks:
    raise SystemExit(f"unknown contract case {case!r}: choose {', '.join(checks)}")

checks[case]()
print(f"Authup {app_version} {case} contract OK")
