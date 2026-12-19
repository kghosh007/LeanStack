#!/usr/bin/env python3
"""
LeanStack TUI (Terminal User Interface) Installer
Delivers an interactive, visual, and telemetry-rich installation experience
styled after Antigravity CLI.
Zero external pip dependencies; uses Python 3 standard library.
"""

import sys
import os
import time
import argparse
import subprocess
import json
import glob
from pathlib import Path
from contextlib import contextmanager, nullcontext
from functools import partial
from collections.abc import Callable, Iterator, Sequence
from typing import NoReturn, Protocol, TypedDict

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core/lib"))

from installer.telemetry import (
    Style, render_banner, render_card,
    interactive_confirm, ProgressSpinner, clear_screen
)
from installer.probe import HardwareProbe, TuningCalculator, TuningDocument, format_summary_card
from installer.provision import (_run as provision_command, _write_text as publish_text, sanitized_detail as redact_detail,
                                 host_maintenance, ProvisionError)
from installer import install_scope as scope
import mariadb_runtime
from php_extensions import PHP_SERIES
from maintenance import MaintenanceBusy, MaintenanceLock
from deployment import (BACKGROUND_UNITS, background_activation_units, install_file, install_helpers, install_units, activate_units,
                        verify_payload, restart_payload, preflight_cron_install, preflight_install_templates, source_revision)
from install_recovery import JOIN_ENV, InstallReceipt, installation, unit_details as query_unit


HOST_ROOT = Path("/")
TuningInput = TuningDocument | str


class HostCommand(Protocol):
    """The provisioner's synchronous command interface consumed by installation phases."""

    def __call__(self, cmd: list[str], *, phase: str, maintenance_lock: MaintenanceLock | None = None,
                 hold_lease: bool = False) -> subprocess.CompletedProcess[str]:
        """Execute one required host command under an optional lease.
        Why: Native validation and publication must propagate the child's failure.
        Args: cmd is an argument vector, phase identifies the operation, maintenance_lock owns the lease and hold_lease keeps it in the waiting launcher.
        How: The provisioner captures text output and raises ProvisionError for a failed required command.
        Returns: The successful subprocess result, including stdout for readiness checks.
        """
        ...


# Declare the subset of each historical collaborator used by the TUI. The
# command, version writer and systemd observer remain owned by their modules.
_run: HostCommand = provision_command
_write_text: Callable[[str, str], None] = publish_text
sanitized_detail: Callable[[object], str] = redact_detail
provision_error: Callable[[str, str, str], ProvisionError] = ProvisionError
unit_details: Callable[[str, str, str, str], dict[str, str]] = query_unit

class HostAudit(TypedDict):
    """Installed package and repository observations used by the preflight display."""

    has_conflicts: bool
    installed_map: dict[str, list[str]]
    stale_repos: list[str]
    stale_keys: list[str]
    total_packages: int


class LeanStackInstaller:
    def __init__(self, dry_run: bool = False, non_interactive: bool = False, php_ver: str = PHP_SERIES[0], *,
                 transactional: bool = False, retain_tuning: bool = False, database: str = "") -> None:
        """Initialize one installer session.
        Why: Phases share the selected runtime, lease and recovery receipt.
        Args: dry_run selects simulation, non_interactive selects unattended execution, php_ver is the primary series, database optionally pins MariaDB, transactional enables recovery and retain_tuning binds the public bootstrap plan.
        How: Initialize empty phase results and leave the host untouched.
        Returns: None.
        """
        self.dry_run = dry_run
        self.non_interactive = non_interactive
        self.selected_php = php_ver
        self.database = database
        self.completed_phases: list[str] = []
        self.failed_phase: str | None = None
        self.warnings: list[str] = []
        self.maintenance_lock: MaintenanceLock | None = None
        self.transactional = transactional
        self.retain_tuning = retain_tuning
        self.receipt: InstallReceipt | None = None
        self.base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def audit_environment(self) -> HostAudit:
        """Inventory installed packages and repository files.
        Why: The operator needs to see existing packages before package metadata preflight.
        Args: None.
        How: Read dpkg status and match known repository and key paths without changing them.
        Returns: Observed package names, suspect paths, total package count and a preflight flag.
        """
        categories = {
            "Web Tier": ["angie", "angie-module-brotli", "nginx", "nginx-common", "nginx-core", "nginx-full", "apache2", "apache2-bin", "apache2-data"],
            "Database Tier": ["mariadb-server", "mariadb-client", "mariadb-common", "mysql-server", "mysql-client", "mysql-common"],
            "Cache Tier": ["valkey", "valkey-server", "valkey-tools", "redis", "redis-server", "redis-tools"],
            "PHP Runtimes": ["php-fpm", *(f"php{v}-fpm" for v in PHP_SERIES)]
        }
        all_pkgs = [p for cat in categories.values() for p in cat]
        installed_map: dict[str, list[str]] = {}
        try:
            res = subprocess.run(
                ["dpkg-query", "-W", "-f=${binary:Package} ${Status}\n"] + all_pkgs,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
            )
            for line in res.stdout.splitlines():
                parts = line.strip().split()
                if len(parts) >= 4 and parts[1] == "install" and parts[2] == "ok" and parts[3] == "installed":
                    pkg_name = parts[0].split(":")[0]
                    for cat, pkgs in categories.items():
                        if pkg_name in pkgs:
                            installed_map.setdefault(cat, []).append(pkg_name)
        except Exception:
            pass

        # Detect stale or corrupted repository files
        stale_repos = []
        for pat in [
            "/etc/apt/sources.list.d/*angie*.list",
            "/etc/apt/sources.list.d/*angie*.sources",
            "/etc/apt/sources.list.d/*mariadb*.list",
            "/etc/apt/sources.list.d/*valkey*.list",
            "/etc/apt/sources.list.d/*redis*.list",
            "/etc/apt/sources.list.d/*ondrej-ubuntu-php*.list",
            "/etc/apt/sources.list.d/*ondrej-ubuntu-php*.sources"
        ]:
            stale_repos.extend(glob.glob(pat))

        # Check for empty files or files containing angie.software
        for f in glob.glob("/etc/apt/sources.list.d/*"):
            if os.path.isfile(f) and f not in stale_repos:
                try:
                    if os.path.getsize(f) == 0:
                        stale_repos.append(f)
                    else:
                        with open(f, "r", errors="ignore") as fp:
                            if "angie.software" in fp.read():
                                stale_repos.append(f)
                except Exception:
                    pass
        stale_repos = sorted(list(set(stale_repos)))

        # Detect stale GPG keys
        stale_keys = glob.glob("/etc/apt/trusted.gpg.d/*angie*.gpg")

        total_installed = sum(len(v) for v in installed_map.values())
        has_conflicts = (total_installed > 0) or (len(stale_repos) > 0) or (len(stale_keys) > 0)

        return {
            "has_conflicts": has_conflicts,
            "installed_map": installed_map,
            "stale_repos": stale_repos,
            "stale_keys": stale_keys,
            "total_packages": total_installed
        }

    def render_audit_card(self, audit: HostAudit) -> None:
        """Display the host preflight inventory.
        Why: Operators need to distinguish an empty host from a populated one.
        Args: audit is the package and repository inventory for this host.
        How: Render the observed categories, paths and preservation policy.
        Returns: None. Writes the operator card to stdout.
        """
        if not audit["has_conflicts"]:
            lines = [
                f"{Style.BOLD}{Style.BRIGHT_GREEN}✔ Host environment is clean and verified!{Style.RESET}",
                "",
                "  No conflicting web servers (Angie/Nginx/Apache2), database engines,",
                "  or corrupted package repositories detected. Ready for LeanStack deployment."
            ]
            print(render_card("PRE-FLIGHT SYSTEM SANITIZATION AUDIT", lines, width=76, color=Style.BRIGHT_GREEN))
            return

        lines = [
            f"{Style.BOLD}{Style.BRIGHT_YELLOW}⚠️  Pre-existing or conflicting system components detected on host:{Style.RESET}",
            ""
        ]
        for cat, pkgs in audit["installed_map"].items():
            if pkgs:
                unique_pkgs = sorted(list(set(pkgs)))
                lines.append(f"  • {Style.BOLD}{cat:<16}{Style.RESET} {', '.join(unique_pkgs)}")

        if audit["stale_repos"]:
            lines.append(f"  • {Style.BOLD}{'Repositories':<16}{Style.RESET} {len(audit['stale_repos'])} stale/broken source list(s)")
            for r in audit["stale_repos"][:2]:
                lines.append(f"    {Style.DIM}- {os.path.basename(r)}{Style.RESET}")
            if len(audit["stale_repos"]) > 2:
                lines.append(f"    {Style.DIM}... and {len(audit['stale_repos']) - 2} more{Style.RESET}")

        lines.extend([
            "",
            f"{Style.BOLD}{Style.BRIGHT_CYAN}🧹 Automated Remediation Strategy:{Style.RESET}",
            "  1. Preserve existing services, packages, configuration and data",
            "  2. Check package metadata and stop on required failures",
            "  3. Report repository conflicts for manual review",
            "  4. Never retry a partial package transaction automatically"
        ])
        print(render_card("PRE-FLIGHT SYSTEM & PACKAGE AUDIT", lines, width=76, color=Style.YELLOW))

    def _fail_phase(self, title: str, error: Exception, spinner: ProgressSpinner) -> NoReturn:
        """Stop at the failed installer phase.
        Why: Later phases cannot depend on partial host publication.
        Args: title identifies the phase, error is the failure and spinner owns its status line.
        How: Record the failed phase and report sanitized details and completed work.
        Returns: Never returns. Exits with status 1.
        """
        self.failed_phase = title
        spinner.fail(f"{title} - ERROR: {sanitized_detail(error)}")
        print("Completed phases: " + ("; ".join(self.completed_phases) or "none"), file=sys.stderr)
        if self.dry_run:
            print("Dry-run stopped. No deployment was performed; correct the failed phase before retrying.", file=sys.stderr)
        else:
            print("Installation stopped. Review the recovery outcome before retrying.", file=sys.stderr)
        raise SystemExit(1)

    @contextmanager
    def _maintenance(self) -> Iterator[MaintenanceLock | None]:
        """Acquire or reuse the installer's host maintenance lease.
        Why: Nested phases must retain the same owner during host mutation.
        Args: None.
        How: Delegate acquisition to the provisioner and restore the previous lease on every exit.
        Returns: Yields the held lease, or None in simulation. Contention propagates.
        """
        previous = self.maintenance_lock
        with host_maintenance(previous, dry_run=self.dry_run) as lock:
            self.maintenance_lock = lock
            try:
                yield lock
            finally:
                self.maintenance_lock = previous

    def sanitize_environment(self, audit: HostAudit) -> None:
        """Run package metadata preflight under the maintenance lease.
        Why: Direct callers and the full installer must use the same ownership rule.
        Args: audit captures the observed package and repository state.
        How: Hold the lease and invoke the package preflight phase.
        Returns: None on success. Preflight failures stop installation.
        """
        with self._maintenance():
            return self._sanitize_environment(audit)

    def _sanitize_environment(self, audit: HostAudit) -> None:
        """Check package metadata while preserving installed services.
        Why: A populated host needs an explicit package-manager error before provisioning.
        Args: audit is the preflight inventory associated with this phase.
        How: Simulate for a dry run or execute the checked APT update and record completion.
        Returns: None on success. A failed command stops this phase.
        """
        title = "Non-destructive package preflight"
        spinner = ProgressSpinner(title)
        if self.dry_run:
            spinner.success("Package preflight simulation; existing host is unchanged.")
            return
        try:
            _run(["apt-get", "update", "-qq", "-o", "APT::Update::Error-Mode=any"], phase=title,
                 maintenance_lock=self.maintenance_lock if self.receipt else None, hold_lease=bool(self.receipt))
        except Exception as error:
            self._fail_phase(title, error, spinner)
        self.completed_phases.append(title)
        spinner.success("Package metadata checked; existing packages, repositories and data preserved.")

    def run(self) -> None:
        """Run the public installer workflow.
        Why: Interactive and unattended installation must share the provisioning phases.
        Args: None.
        How: Resolve tuning and operator selections, inventory the host and run deployment with its lease and optional recovery receipt.
        Returns: None on success. Cancellation, contention and provisioning failures propagate.
        """
        clear_screen()
        print(render_banner())

        # Step 1: Hardware Probing & Auto-Tuning
        print(f"{Style.BOLD}{Style.BRIGHT_CYAN}>>> Step 1/4: Probing Host Hardware & Calculating Optimal Tuning Profiles...{Style.RESET}")
        time.sleep(0.3)
        lock = self.maintenance_lock
        if self.retain_tuning and not self.dry_run and (lock is None or not lock.inherited):
            raise RuntimeError("Retaining tuning requires the public install.sh maintenance lease")
        saved = scope.retained_tuning(HOST_ROOT, self.selected_php) if self.retain_tuning else None
        profile_data: TuningInput
        if saved is None:
            hw = HardwareProbe().probe_all()
            document = TuningCalculator(hw).generate_full_profile()
            # Publish before displaying the selection. Even the following audit can be interrupted.
            if self.retain_tuning and not self.dry_run and lock is not None:
                profile_data = scope.retain_tuning(HOST_ROOT, self.selected_php, document, lock)
            else:
                profile_data = document
            print(format_summary_card(document))
        else:
            profile_data = saved
            print(f"Using original PHP {self.selected_php} tuning from {HOST_ROOT / scope.TUNING_RECORD}.")
        print("")

        # Step 2: System Audit & Sanitization
        print(f"{Style.BOLD}{Style.BRIGHT_CYAN}>>> Step 2/4: Host Environment Audit & Package Sanitization...{Style.RESET}\n")
        time.sleep(0.2)
        audit = self.audit_environment()
        self.render_audit_card(audit)
        print("")

        # Step 3: Core System Configuration (unless non-interactive)
        if not self.non_interactive:
            print(f"\n{Style.BOLD}{Style.BRIGHT_CYAN}>>> Step 3/4: Core System Configuration{Style.RESET}\n")
            
            print(f"PHP (primary first): {self.selected_php}")
            print(f"Database: {self.database or 'system default'}")
            print(f"\n{Style.DIM}Note: Site profiles, admin credentials, and themes are managed post-install via cpctl.{Style.RESET}")
            print("")
            proceed = interactive_confirm("Apply hardware auto-tuning and begin LeanStack deployment?", default=True)
            if not proceed:
                print(f"\n{Style.YELLOW}Installation aborted by user.{Style.RESET}")
                sys.exit(130)

        # Step 4: Execution Pipeline
        print(f"\n{Style.BOLD}{Style.BRIGHT_CYAN}>>> Step 4/4: Executing LeanStack Provisioning Pipeline...{Style.RESET}\n")
        with self._maintenance() as lock:
            operation = installation(lock) if self.transactional and not self.dry_run else nullcontext()
            with operation as receipt:
                self.receipt = receipt
                if audit["has_conflicts"] and not self.dry_run:
                    with scope.record(receipt, 'package metadata preflight', packages=True):
                        self.sanitize_environment(audit)
                self.execute_pipeline(profile_data)
            self.render_completion_card()

    def execute_pipeline(self, tuning_data: TuningInput) -> None:
        """Run all installation phases under one lease.
        Why: Programmatic pipeline callers need the same exclusion as the public installer.
        Args: tuning_data is the resolved host tuning document.
        How: Reuse an active lease or acquire one before entering the phase sequence.
        Returns: None on success. Contention and phase failures propagate.
        """
        with self._maintenance():
            if not self.dry_run:
                preflight_install_templates(Path(self.base_dir) / "core", HOST_ROOT)
            return self._execute_pipeline(tuning_data)

    def _execute_pipeline(self, tuning_data: TuningInput) -> None:
        """Execute and report the ordered installation phases.
        Why: A successful deployment requires all preceding phases to finish.
        Args: tuning_data contains the resolved service settings shared by the phases.
        How: Invoke provisioning, control-plane publication and background deployment in order, recording each result.
        Returns: None on success. Stop on the first failed phase.
        """
        phases = [
            ("Provision Valkey, MariaDB, Angie, and PHP from the tuning profile", self._run_provision),
            ("Phase 6: Master Control Plane (Deploying /usr/local/bin/cpctl)", self._run_phase6),
            ("Phase 7: Centralized Anti-Thundering Cron & Background Watchers", self._run_phase7)
        ]

        total = len(phases)
        for idx, (title, func) in enumerate(phases, 1):
            spinner = ProgressSpinner(f"[{idx}/{total}] {title}")
            start_time = time.time()
            try:
                # Animate a few ticks
                for _ in range(4):
                    spinner.step()
                    time.sleep(0.08)
                
                # Execute the phase action
                func(tuning_data, spinner)
                
                elapsed = round(time.time() - start_time, 1)
                self.completed_phases.append(title)
                spinner.success(f"[{idx}/{total}] {title} {Style.DIM}({elapsed}s){Style.RESET}")
            except Exception as e:
                self._fail_phase(title, e, spinner)

    def _run_provision(self, tuning: TuningInput, spinner: ProgressSpinner) -> None:
        """Provision host services under the installation lease.
        Why: The service child must act as part of the same maintenance operation.
        Args: tuning contains service settings and spinner owns the phase display.
        How: Acquire or reuse the lease before starting the checked provisioning child.
        Returns: None on success. Child or lease failures propagate.
        """
        with self._maintenance():
            return self._provision_child(tuning, spinner)

    def _provision_child(self, tuning: TuningInput, spinner: ProgressSpinner) -> None:
        """Pass the tuning document to the service provisioner.
        Why: The subprocess must receive the selected PHP and recovery operation with bounded descriptor inheritance.
        Args: tuning is the effective host document and spinner is the pipeline's progress display.
        How: Send JSON on stdin, pass the held lease, check child status and refresh the receipt after success.
        Returns: None on success. Unsupported targets and child failures raise RuntimeError.
        """
        if not self.dry_run and os.path.abspath(os.environ.get("LEANSTACK_ROOT", "/")) != "/":
            raise RuntimeError("Offline roots require installer.provision --root; the host TUI cannot certify an offline render as deployment.")
        cmd = [
            sys.executable, "-m", "installer.provision",
            *(item for version in self.selected_php.split(",") for item in ("--php", version)),
            "--profile", "-",
        ]
        if self.database:
            cmd.append("--database=" + self.database)
        if self.dry_run:
            cmd.append("--dry-run")
        env = None
        pass_fds: tuple[int, ...] = ()
        if self.maintenance_lock:
            options = self.maintenance_lock.child_options()
            env, pass_fds = options["env"], options["pass_fds"]
        if self.receipt:
            if env is None:
                raise RuntimeError("Installer receipt requires a held maintenance lease")
            env[JOIN_ENV] = self.receipt.directory.name
        payload = tuning if isinstance(tuning, str) else json.dumps(tuning)
        proc = subprocess.run(cmd, input=payload, text=True, cwd=self.base_dir,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, pass_fds=pass_fds)
        if proc.returncode != 0:
            for line in proc.stderr.splitlines():
                if line.startswith("Completed phases:"):
                    print("Provisioning " + sanitized_detail(line), file=sys.stderr)
            raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or "provision failed")
        if self.receipt:
            self.receipt.reload()
        if proc.stderr.strip():
            warning = sanitized_detail(proc.stderr)
            self.warnings.append(warning)
            print(warning, file=sys.stderr)
        if self.dry_run:
            for version in self.selected_php.split(","):
                if f"php{version}" not in proc.stdout:
                    raise RuntimeError(f"provision dry-run did not list php{version}")
            print(proc.stdout, end="")

    def _seed_profiles(self, destination: Path) -> None:
        """Seed fresh WordPress profiles with the reviewed primary PHP version.
        Why: The package default may be absent when a host selects a different runtime.
        Args: destination is the mutable host profile file under the installation lease.
        How: Preserve existing entries and replace only the stock PHP setting before atomic publication.
        Returns: None. Unreadable or unsafe package sources and failed writes abort deployment.
        """
        if os.path.lexists(destination):
            return
        source = Path(self.base_dir) / "core/config/profiles.yaml"
        if source.is_symlink() or not source.is_file():
            raise ValueError("Expected a regular profiles.yaml in the installer payload")
        primary = self.selected_php.split(",")[0]
        content = source.read_text(encoding="utf-8")
        seeded = content.replace(f'\n  php: "{PHP_SERIES[0]}"\n', f'\n  php: "{primary}"\n')
        _write_text(str(destination), seeded)

    def _run_phase6(self, tuning: TuningInput, spinner: ProgressSpinner) -> None:
        """Publish the local control plane under recovery tracking.
        Why: Command and template changes must be attributable to the installation.
        Args: tuning holds the host settings and spinner is the phase display.
        How: Acquire the lease and record the control-plane paths around publication.
        Returns: None on success. Publication and recovery failures propagate.
        """
        with self._maintenance():
            paths = scope.control_paths(Path(self.base_dir)) if self.receipt else ()
            with scope.record(self.receipt, 'control plane deployment', paths):
                return self._deploy_control_plane(tuning, spinner)

    def _deploy_control_plane(self, tuning: TuningInput, spinner: ProgressSpinner) -> None:
        """Install and verify commands, templates and the control registry.
        Why: The installer must record a usable CLI before reporting its installed version.
        Args: tuning is the resolved service document and spinner is the phase display.
        How: Publish helpers and commands, verify deployed files, migrate the schema and write the version record.
        Returns: None on success. Missing or invalid payloads and failed commands stop publication.
        """
        if self.dry_run:
            time.sleep(0.3)
            return
        existing_cron = preflight_cron_install(Path(self.base_dir) / 'core', Path('/'))
        # Helpers must be complete before installing commands that import them.
        library = Path(self.base_dir) / "core/lib"
        policies = restart_payload(Path("/etc/needrestart"), library)
        install_helpers(library, "/etc/lsctl/lib")
        for source, destination, mode in policies:
            if not destination.exists():
                install_file(source, destination, mode=mode)

        # Install all control plane binaries into /usr/local/bin
        legacy_names = {
            "cpctl", "cp-upgrade", "cp-gatekeeper", "cp-nginx-linter",
            "cp-cron-queue", "cp-cf-sync", "cp-watcher", "cp-autoupdate",
            "cp-db-tune"
        }
        bin_dir = os.path.join(self.base_dir, "core", "bin")
        if not os.path.isdir(bin_dir):
            raise FileNotFoundError("Required control-plane binary directory is missing")
        if os.path.exists(bin_dir):
            for b in os.listdir(bin_dir):
                if b in legacy_names or b.startswith("cp-") or b == "cpctl":
                    continue
                if existing_cron and b == 'ls-cron-queue':
                    continue
                src = os.path.join(bin_dir, b)
                if os.path.isfile(src):
                    dest = f"/usr/local/bin/{b}"
                    if not os.path.islink(src) and not b.startswith("."):
                        install_file(src, dest, mode=0o755)

            legacy_links = [
                ("cpctl", "lsctl"),
                ("cp-upgrade", "ls-upgrade"),
                ("cp-gatekeeper", "ls-gatekeeper"),
                ("cp-nginx-linter", "ls-nginx-linter"),
                ("cp-cron-queue", "ls-cron-queue"),
                ("cp-cf-sync", "ls-cf-sync"),
                ("cp-watcher", "ls-watcher"),
                ("cp-autoupdate", "ls-autoupdate"),
                ("cp-db-tune", "ls-db-tune")
            ]
            for leg_name, target_name in legacy_links:
                if existing_cron and leg_name == 'cp-cron-queue':
                    continue
                leg_path = f"/usr/local/bin/{leg_name}"
                if os.path.islink(leg_path) or os.path.exists(leg_path):
                    os.remove(leg_path)
                os.symlink(target_name, leg_path)

        # Populate /etc/lsctl/templates and baseline profiles
        os.makedirs("/etc/lsctl/templates", exist_ok=True)
        os.makedirs("/etc/leanstack", exist_ok=True)
        os.makedirs("/var/lib/lsctl", mode=0o700, exist_ok=True)
        os.makedirs("/var/log/lsctl", exist_ok=True)
        
        # Legacy compatibility links
        if not os.path.exists("/etc/cpctl"):
            os.symlink("/etc/lsctl", "/etc/cpctl")
        if not os.path.exists("/var/lib/cpctl"):
            os.symlink("/var/lib/lsctl", "/var/lib/cpctl")
        if not os.path.exists("/var/log/cpctl"):
            os.symlink("/var/log/lsctl", "/var/log/cpctl")

        tpl_dir = os.path.join(self.base_dir, "core", "templates")
        if os.path.exists(tpl_dir):
            for t in os.listdir(tpl_dir):
                destination = Path("/etc/lsctl/templates") / t
                if not os.path.lexists(destination):
                    install_file(os.path.join(tpl_dir, t), destination)
        verify_payload(os.path.join(self.base_dir, "core"), "/usr/local/bin", "/etc/lsctl/lib",
                       template_target="/etc/lsctl/templates")
        _run([sys.executable, "/etc/lsctl/lib/log_rotation.py", "install"],
             phase="host log rotation", maintenance_lock=self.maintenance_lock)

        self._seed_profiles(Path("/etc/lsctl/profiles.yaml"))

        # Load centralized version configuration
        v_file = os.path.join(self.base_dir, "core", "version.json")
        v_num = "1.3.0"
        if os.path.exists(v_file):
            try:
                with open(v_file, "r") as f_v:
                    v_num = json.load(f_v).get("version", "1.3.0")
            except Exception:
                pass

        # Initialize schema before reporting an installed schema version.
        registry = scope.registry_paths(self.receipt.root) if self.receipt else ()
        with scope.record(self.receipt, 'control-plane schema', registry):
            _run([sys.executable, os.path.join(bin_dir, "ls-upgrade"), "--migrate-only", "--no-git-pull",
                  "--repo-dir", self.base_dir], phase="control-plane schema", maintenance_lock=self.maintenance_lock)

        # Initialize version record
        version_data = {
            "version": v_num,
            "installed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "git_commit": source_revision(self.base_dir),
            "schema_version": 2
        }
        _write_text("/etc/leanstack/version.json", json.dumps(version_data, indent=2))

    def _run_phase7(self, tuning: TuningInput, spinner: ProgressSpinner) -> None:
        """Deploy background services inside the installer transaction.
        Why: Unit files and activation state must be recoverable together.
        Args: tuning contains host settings and spinner is the phase display.
        How: Hold the lease and record the known background files and units during deployment.
        Returns: None on success. Activation and recovery failures propagate.
        """
        with self._maintenance():
            paths = scope.background_paths(Path(self.base_dir), self.receipt.root) if self.receipt else ()
            with scope.record(self.receipt, 'background service deployment', paths, units=BACKGROUND_UNITS):
                return self._deploy_background_units(tuning, spinner)

    def _deploy_background_units(self, tuning: TuningInput, spinner: ProgressSpinner) -> None:
        """Install host jobs and preserve the operator's cron timer policy.
        Why: Upgrades must honor a paused timer while checking new service activation.
        Args: tuning contains the host settings and spinner is the phase display.
        How: Observe existing timers, publish units, restore their activation policy and check readiness when transactional.
        Returns: None on success. A policy mismatch or failed readiness check raises ProvisionError.
        """
        if self.dry_run:
            time.sleep(0.3)
            return
        run = partial(_run, phase="background service deployment")
        timer = "cp-cron.timer"
        properties = ("LoadState", "ActiveState", "UnitFileState")
        prior = unit_details(timer, *properties)
        migrate_legacy = False
        if prior.get("LoadState") == "not-found":
            prior = unit_details("ls-cron.timer", *properties)
            migrate_legacy = prior.get("LoadState") == "loaded"
        selected = background_activation_units(prior)
        install_units(os.path.join(self.base_dir, "systemd"), "/etc/systemd/system", run)
        activate_units(run, selected)
        if migrate_legacy:
            if prior["UnitFileState"] == "enabled":
                run(["systemctl", "enable", timer])
            if prior["ActiveState"] == "active":
                run(["systemctl", "start", timer])
        if timer not in selected:
            observed = unit_details(timer, *properties)
            if (observed.get("LoadState") != "loaded" or observed.get("ActiveState") != prior["ActiveState"]
                    or observed.get("UnitFileState") not in ("disabled", "indirect", "static", "enabled")
                    or (observed["UnitFileState"] == "enabled") != (prior["UnitFileState"] == "enabled")):
                raise provision_error("postcheck", "cron timer", "Operator timer settings changed during installation")
        if self.receipt:
            for unit in selected:
                run(["systemctl", "is-active", "--quiet", unit])
            ready = run(["curl", "--fail", "--silent", "--show-error", "--noproxy", "*",
                         "--max-time", "5", "http://127.0.0.1:9089/__leanstack_ready"])
            if ready.stdout != "leanstack-angie-ready\n":
                raise provision_error('postcheck', 'Angie readiness', 'Unexpected response body')

    def render_completion_card(self) -> None:
        """Summarize a completed installer or simulation run.
        Why: Operators need an accurate result and the installed CLI entry points.
        Args: None.
        How: Render the dry-run result or the active PHP series and available commands.
        Returns: None. Writes the result to stdout.
        """
        title = "LEANSTACK DRY RUN COMPLETE" if self.dry_run else "LEANSTACK DEPLOYMENT COMPLETE"
        if self.dry_run:
            print("\n" + render_card(title, ["Simulation complete. No deployment was performed."], width=76, color=Style.BRIGHT_CYAN))
            return
        content = [
            f"{Style.BOLD}{Style.BRIGHT_GREEN}✔ LeanStack has been successfully provisioned and tuned!{Style.RESET}",
            "",
            f"  {Style.BOLD}PHP (primary first):{Style.RESET} PHP {self.selected_php}",
            f"  {Style.BOLD}Control Plane CLI:{Style.RESET}  /usr/local/bin/lsctl (alias: cpctl)",
            "",
            f"{Style.BOLD}{Style.BRIGHT_CYAN}⚡ QUICK START CLI COMMANDS:{Style.RESET}",
            f"  {Style.BRIGHT_WHITE}sudo lsctl profile:list{Style.RESET}                                 (View operational profiles)",
            f"  {Style.BRIGHT_WHITE}sudo lsctl wp:create --domain=example.com --profile=agency_woocommerce{Style.RESET}",
            f"  {Style.BRIGHT_WHITE}sudo lsctl site:list{Style.RESET}",
            f"  {Style.BRIGHT_WHITE}sudo lsctl doctor{Style.RESET}",
            "",
            f"{Style.DIM}Manage profiles anytime: lsctl profile:list, profile:show, profile:create{Style.RESET}",
            f"{Style.DIM}Documentation & architecture guides: /opt/leanstack/README.md{Style.RESET}"
        ]
        if self.warnings:
            content.append("Completed with warnings; review the optional-operation warnings above.")
        print("\n" + render_card(title, content, width=76, color=Style.BRIGHT_GREEN))

def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch the installer command.
    Why: Shell and module entry points use the same arguments and exit statuses.
    Args: argv is the optional argument list. None uses the process arguments.
    How: Select the PHP series and execution mode, run the installer and sanitize reported failures.
    Returns: Status 0 on success, 75 on contention or 1 on a handled failure. Argument errors use argparse status.
    """
    parser = argparse.ArgumentParser(description="LeanStack TUI Installer")
    parser.add_argument("--dry-run", action="store_true", help="Simulate installation without modifying host system")
    parser.add_argument("--non-interactive", action="store_true", help="Run without interactive prompts")
    parser.add_argument("--php", default=PHP_SERIES[0], help="Default primary PHP runtime (Default: 8.5)")
    parser.add_argument("--retain-tuning", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--database", choices=mariadb_runtime.DATABASES, default="")
    args = parser.parse_args(argv)
    versions = args.php.split(",")
    if len(versions) != len(set(versions)) or any(v not in PHP_SERIES for v in versions):
        parser.error("Expected distinct PHP 8.1–8.5 series, primary first")
    if args.retain_tuning and not args.non_interactive:
        parser.error("Retained bootstrap tuning requires the resolved non-interactive settings")

    installer = LeanStackInstaller(
        dry_run=args.dry_run,
        non_interactive=args.non_interactive,
        php_ver=args.php,
        database=args.database,
        transactional=True,
        retain_tuning=args.retain_tuning,
    )
    try:
        lease = installer._maintenance() if args.retain_tuning and not args.dry_run else nullcontext()
        with lease:
            installer.run()
    except MaintenanceBusy as error:
        print(f"BUSY: {error}", file=sys.stderr)
        return 75
    except (ProvisionError, RuntimeError, OSError, ValueError, KeyboardInterrupt, subprocess.SubprocessError) as error:
        print(f"ERROR: {sanitized_detail(error) or 'Installation interrupted'}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
