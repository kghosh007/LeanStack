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
from typing import Dict, Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core/lib"))

from installer.telemetry import (
    Style, render_banner, render_card, interactive_select,
    interactive_confirm, ProgressSpinner, clear_screen
)
from installer.probe import HardwareProbe, TuningCalculator, format_summary_card
from installer.provision import _run, _write_text, sanitized_detail, host_maintenance, ProvisionError
from installer import install_scope as scope
from maintenance import MaintenanceBusy
from deployment import (BACKGROUND_UNITS, background_activation_units, install_file, install_helpers, install_units, activate_units,
                        verify_payload, preflight_cron_install)
from install_recovery import JOIN_ENV, installation, unit_details

class LeanStackInstaller:
    def __init__(self, dry_run: bool = False, non_interactive: bool = False, php_ver: str = "8.5", *,
                 transactional: bool = False):
        self.dry_run = dry_run
        self.non_interactive = non_interactive
        self.selected_php = php_ver
        self.completed_phases = []
        self.failed_phase = None
        self.warnings = []
        self.maintenance_lock = None
        self.transactional = transactional
        self.receipt = None
        self.base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def audit_environment(self) -> Dict[str, Any]:
        """Detects pre-installed conflicting packages, stale repository lists, and invalid keys."""
        categories = {
            "Web Tier": ["angie", "angie-module-brotli", "nginx", "nginx-common", "nginx-core", "nginx-full", "apache2", "apache2-bin", "apache2-data"],
            "Database Tier": ["mariadb-server", "mariadb-client", "mariadb-common", "mysql-server", "mysql-client", "mysql-common"],
            "Cache Tier": ["valkey", "valkey-server", "valkey-tools", "redis", "redis-server", "redis-tools"],
            "PHP Runtimes": ["php-fpm", "php8.1-fpm", "php8.2-fpm", "php8.3-fpm", "php8.4-fpm", "php8.5-fpm"]
        }
        all_pkgs = [p for cat in categories.values() for p in cat]
        installed_map = {}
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

    def render_audit_card(self, audit: Dict[str, Any]):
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

    def _fail_phase(self, title, error, spinner):
        self.failed_phase = title
        spinner.fail(f"{title} - ERROR: {sanitized_detail(error)}")
        print("Completed phases: " + ("; ".join(self.completed_phases) or "none"), file=sys.stderr)
        if self.dry_run:
            print("Dry-run stopped. No deployment was performed; correct the failed phase before retrying.", file=sys.stderr)
        else:
            print("Installation stopped. Review the recovery outcome before retrying.", file=sys.stderr)
        raise SystemExit(1)

    @contextmanager
    def _maintenance(self):
        previous = self.maintenance_lock
        with host_maintenance(previous, dry_run=self.dry_run) as lock:
            self.maintenance_lock = lock
            try:
                yield lock
            finally:
                self.maintenance_lock = previous

    def sanitize_environment(self, audit: Dict[str, Any]):
        with self._maintenance():
            return self._sanitize_environment(audit)

    def _sanitize_environment(self, audit: Dict[str, Any]):
        """Keep the legacy entry point, but never purge an existing host automatically."""
        title = "Non-destructive package preflight"
        spinner = ProgressSpinner(title)
        if self.dry_run:
            spinner.success("Package preflight simulation; existing host is unchanged.")
            return
        try:
            options = {'maintenance_lock': self.maintenance_lock, 'hold_lease': True} if self.receipt else {}
            _run(["apt-get", "update", "-qq", "-o", "APT::Update::Error-Mode=any"], phase=title, **options)
        except Exception as error:
            self._fail_phase(title, error, spinner)
        self.completed_phases.append(title)
        spinner.success("Package metadata checked; existing packages, repositories and data preserved.")

    def run(self):
        clear_screen()
        print(render_banner())

        # Step 1: Hardware Probing & Auto-Tuning
        print(f"{Style.BOLD}{Style.BRIGHT_CYAN}>>> Step 1/4: Probing Host Hardware & Calculating Optimal Tuning Profiles...{Style.RESET}")
        time.sleep(0.3)
        probe = HardwareProbe()
        hw = probe.probe_all()
        calculator = TuningCalculator(hw)
        profile_data = calculator.generate_full_profile()
        
        print(format_summary_card(profile_data))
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
            
            php_options = [
                ("8.5", "PHP 8.5 (Latest Stable — Peak performance & modern JIT compiler)"),
                ("8.4", "PHP 8.4 (Established LTS — Rock-solid ecosystem stability)"),
                ("8.3", "PHP 8.3 (Mature LTS — Wide plugin ecosystem support)"),
                ("8.2", "PHP 8.2 (Legacy standard)"),
                ("8.6", "PHP 8.6 (Cutting edge / Experimental development branch)")
            ]
            php_idx = interactive_select("Select Primary System PHP Runtime", php_options, 0)
            self.selected_php = php_options[php_idx][0]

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

    def execute_pipeline(self, tuning_data: Dict[str, Any]):
        with self._maintenance():
            return self._execute_pipeline(tuning_data)

    def _execute_pipeline(self, tuning_data: Dict[str, Any]):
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

    def _run_provision(self, tuning: Dict[str, Any], spinner: ProgressSpinner):
        with self._maintenance():
            return self._provision_child(tuning, spinner)

    def _provision_child(self, tuning: Dict[str, Any], spinner: ProgressSpinner):
        if not self.dry_run and os.path.abspath(os.environ.get("LEANSTACK_ROOT", "/")) != "/":
            raise RuntimeError("Offline roots require installer.provision --root; the host TUI cannot certify an offline render as deployment.")
        cmd = [
            sys.executable, "-m", "installer.provision",
            "--php", self.selected_php,
            "--profile", "-",
        ]
        if self.dry_run:
            cmd.append("--dry-run")
        options = self.maintenance_lock.child_options() if self.maintenance_lock else {}
        if self.receipt:
            options['env'][JOIN_ENV] = self.receipt.directory.name
        proc = subprocess.run(cmd, input=json.dumps(tuning), text=True, cwd=self.base_dir,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)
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
        if self.dry_run and f"php{self.selected_php}" not in proc.stdout:
            raise RuntimeError(f"provision dry-run did not list php{self.selected_php}")

    def _run_phase6(self, tuning: Dict[str, Any], spinner: ProgressSpinner):
        with self._maintenance():
            paths = scope.control_paths(Path(self.base_dir)) if self.receipt else ()
            with scope.record(self.receipt, 'control plane deployment', paths):
                return self._deploy_control_plane(tuning, spinner)

    def _deploy_control_plane(self, tuning: Dict[str, Any], spinner: ProgressSpinner):
        if self.dry_run:
            time.sleep(0.3)
            return
        existing_cron = preflight_cron_install(Path(self.base_dir) / 'core', Path('/'))
        # Helpers must be complete before installing commands that import them.
        install_helpers(os.path.join(self.base_dir, "core", "lib"), "/etc/lsctl/lib")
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
                install_file(os.path.join(tpl_dir, t), os.path.join("/etc/lsctl/templates", t))
        verify_payload(os.path.join(self.base_dir, "core"), "/usr/local/bin", "/etc/lsctl/lib",
                       template_target="/etc/lsctl/templates")
        _run([sys.executable, "/etc/lsctl/lib/log_rotation.py", "install"],
             phase="host log rotation", maintenance_lock=self.maintenance_lock)

        prof_src = os.path.join(self.base_dir, "core", "config", "profiles.yaml")
        if os.path.exists(prof_src) and not os.path.exists("/etc/lsctl/profiles.yaml"):
            install_file(prof_src, "/etc/lsctl/profiles.yaml")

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
            "git_commit": "HEAD",
            "schema_version": 2
        }
        _write_text("/etc/leanstack/version.json", json.dumps(version_data, indent=2))

    def _run_phase7(self, tuning: Dict[str, Any], spinner: ProgressSpinner):
        with self._maintenance():
            paths = scope.background_paths(Path(self.base_dir), self.receipt.root) if self.receipt else ()
            with scope.record(self.receipt, 'background service deployment', paths, units=BACKGROUND_UNITS):
                return self._deploy_background_units(tuning, spinner)

    def _deploy_background_units(self, tuning: Dict[str, Any], spinner: ProgressSpinner) -> None:
        """Install host jobs under the maintenance lease and preserve a running or paused cron timer."""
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
                raise ProvisionError("postcheck", "cron timer", "Operator timer settings changed during installation")
        if self.receipt:
            for unit in selected:
                run(["systemctl", "is-active", "--quiet", unit])
            ready = run(["curl", "--fail", "--silent", "--show-error", "--noproxy", "*",
                         "--max-time", "5", "http://127.0.0.1:9089/__leanstack_ready"])
            if ready.stdout != "leanstack-angie-ready\n":
                raise ProvisionError('postcheck', 'Angie readiness', 'Unexpected response body')

    def render_completion_card(self):
        title = "LEANSTACK DRY RUN COMPLETE" if self.dry_run else "LEANSTACK DEPLOYMENT COMPLETE"
        if self.dry_run:
            print("\n" + render_card(title, ["Simulation complete. No deployment was performed."], width=76, color=Style.BRIGHT_CYAN))
            return
        content = [
            f"{Style.BOLD}{Style.BRIGHT_GREEN}✔ LeanStack has been successfully provisioned and tuned!{Style.RESET}",
            "",
            f"  {Style.BOLD}Primary System PHP:{Style.RESET} PHP {self.selected_php}",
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

def main(argv=None):
    parser = argparse.ArgumentParser(description="LeanStack TUI Installer")
    parser.add_argument("--dry-run", action="store_true", help="Simulate installation without modifying host system")
    parser.add_argument("--non-interactive", action="store_true", help="Run without interactive prompts")
    parser.add_argument("--php", default="8.5", help="Default primary PHP runtime (Default: 8.5)")
    args = parser.parse_args(argv)

    installer = LeanStackInstaller(
        dry_run=args.dry_run,
        non_interactive=args.non_interactive,
        php_ver=args.php,
        transactional=True,
    )
    try:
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
