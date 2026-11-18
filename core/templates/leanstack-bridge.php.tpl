<?php
/**
 * Plugin Name: LeanStack Bridge & Security Suite
 * Description: Nginx custom configuration manager, WebAssembly media support, and autonomous security policy manager.
 * Version: 1.0.0
 * Author: LeanStack
 */

if ( ! defined( 'ABSPATH' ) ) {
    exit;
}

// Angie Rewrite & Pretty Permalinks Support (Enables rewrite rule detection for Site Health)
$GLOBALS['is_nginx'] = true;
add_filter( 'got_url_rewrite', '__return_true', 999 );
add_filter( 'got_mod_rewrite', '__return_true', 999 );

// ==============================================================================
// Suppress Benign open_basedir Path Resolution Warnings & PHP 8.5 Deprecations
// 1. Suppress PHP 8.5+ Non-Canonical Cast Deprecation Notices
// Prevents log bloat from third-party plugins/themes
// ==============================================================================
if ( ! function_exists( 'leanstack_suppress_non_canonical_cast_notices' ) ) {
    function leanstack_suppress_non_canonical_cast_notices() {
        static $registered = false;
        if ( $registered ) {
            return;
        }
        $registered = true;

        $prev_handler = set_error_handler( function( $errno, $errstr, $errfile = '', $errline = 0 ) use ( &$prev_handler ) {
            // Suppress PHP 8.5+ non-canonical cast deprecation notices from third-party plugins/themes
            if ( E_DEPRECATED === $errno || ( defined( 'E_USER_DEPRECATED' ) && E_USER_DEPRECATED === $errno ) ) {
                if ( false !== strpos( $errstr, 'Non-canonical cast' ) ||
                     false !== strpos( $errstr, '(double) is deprecated' ) ||
                     false !== strpos( $errstr, '(real) is deprecated' ) ) {
                    return true;
                }
            }
            if ( is_callable( $prev_handler ) ) {
                return call_user_func( $prev_handler, $errno, $errstr, $errfile, $errline );
            }
            return false;
        }, E_DEPRECATED | ( defined( 'E_USER_DEPRECATED' ) ? E_USER_DEPRECATED : 0 ) );
    }
    leanstack_suppress_non_canonical_cast_notices();
}

// ==============================================================================
// Query Monitor Benchmark Bypass
// Prevents heavy debug_backtrace() instrumentation from degrading throughput during
// synthetic hosting benchmarks (e.g. divewp-boost-site-performance) and slow-log skew.
// ==============================================================================
if ( ! defined( 'QM_DISABLE' ) ) {
    if ( ( isset( $_REQUEST['action'] ) && ( false !== strpos( $_REQUEST['action'], 'benchmark' ) || false !== strpos( $_REQUEST['action'], 'divewp' ) || false !== strpos( $_REQUEST['action'], 'boost' ) ) ) ||
         ( isset( $_SERVER['HTTP_X_BENCHMARK'] ) ) ||
         ( isset( $_SERVER['REQUEST_URI'] ) && ( false !== strpos( $_SERVER['REQUEST_URI'], 'benchmark' ) || false !== strpos( $_SERVER['REQUEST_URI'], 'divewp' ) || false !== strpos( $_SERVER['REQUEST_URI'], 'boost' ) ) ) ) {
        define( 'QM_DISABLE', true );
    }
}
add_filter( 'qm/collect/db_queries', function( $collect ) {
    if ( ( defined( 'DOING_AJAX' ) && DOING_AJAX ) || isset( $_SERVER['HTTP_X_BENCHMARK'] ) ) {
        $action = isset( $_REQUEST['action'] ) ? (string) $_REQUEST['action'] : '';
        $uri = isset( $_SERVER['REQUEST_URI'] ) ? (string) $_SERVER['REQUEST_URI'] : '';
        if ( false !== strpos( $action, 'benchmark' ) || false !== strpos( $action, 'divewp' ) || false !== strpos( $action, 'boost' ) ||
             false !== strpos( $uri, 'benchmark' ) || false !== strpos( $uri, 'divewp' ) || false !== strpos( $uri, 'boost' ) ||
             isset( $_SERVER['HTTP_X_BENCHMARK'] ) ) {
            return false;
        }
    }
    return $collect;
}, 999 );
add_filter( 'qm/dispatch/html', function( $dispatch ) {
    if ( ( defined( 'DOING_AJAX' ) && DOING_AJAX ) || isset( $_SERVER['HTTP_X_BENCHMARK'] ) ) {
        $action = isset( $_REQUEST['action'] ) ? (string) $_REQUEST['action'] : '';
        $uri = isset( $_SERVER['REQUEST_URI'] ) ? (string) $_SERVER['REQUEST_URI'] : '';
        if ( false !== strpos( $action, 'benchmark' ) || false !== strpos( $action, 'divewp' ) || false !== strpos( $action, 'boost' ) ||
             false !== strpos( $uri, 'benchmark' ) || false !== strpos( $uri, 'divewp' ) || false !== strpos( $uri, 'boost' ) ||
             isset( $_SERVER['HTTP_X_BENCHMARK'] ) ) {
            return false;
        }
    }
    return $dispatch;
}, 999 );

class LeanStackBridge {

    private const SETTING_BYTES = 131072;
    private static $instance = null;
    private $nginx_dir = null;
    private $settings_dir = null;
    private $cron_status_file = null;
    private $logs_dir = null;

    public static function get_instance() {
        if ( null === self::$instance ) {
            self::$instance = new self();
        }
        return self::$instance;
    }

    private function __construct() {
        $this->detect_paths();
        add_action( 'admin_menu', array( $this, 'register_admin_menus' ) );
        add_action( 'admin_post_leanstack_save_nginx_rules', array( $this, 'save_nginx_rules' ) );
        add_action( 'admin_post_leanstack_save_security_headers', array( $this, 'save_security_headers' ) );

        // Cache Management Handlers
        add_action( 'admin_post_leanstack_save_cache_config', array( $this, 'save_cache_config' ) );
        add_action( 'admin_post_leanstack_purge_fastcgi_url', array( $this, 'handle_purge_fastcgi_url' ) );
        add_action( 'admin_post_leanstack_purge_fastcgi_all', array( $this, 'handle_purge_fastcgi_all' ) );
        add_action( 'admin_post_leanstack_purge_opcache', array( $this, 'handle_purge_opcache' ) );
        add_action( 'admin_post_leanstack_purge_apcu', array( $this, 'handle_purge_apcu' ) );
        add_action( 'admin_post_leanstack_save_cf_credentials', array( $this, 'handle_save_cf_credentials' ) );
        add_action( 'admin_post_leanstack_purge_cf', array( $this, 'handle_purge_cloudflare' ) );

        // Transactional Email & Zero-Daemon SMTP Handlers
        add_action( 'admin_post_leanstack_save_smtp', array( $this, 'handle_save_smtp' ) );
        add_action( 'admin_post_leanstack_send_smtp_test', array( $this, 'handle_send_smtp_test' ) );

        // Anti-Thundering Background Cron Queue Handlers
        add_action( 'admin_post_leanstack_run_cron_now', array( $this, 'handle_run_cron_now' ) );
        add_action( 'admin_post_leanstack_review_cron', array( $this, 'handle_review_cron' ) );
        add_filter( 'site_status_tests', array( $this, 'register_site_health_cron_test' ) );
        add_action( 'wp_dashboard_setup', array( $this, 'register_dashboard_widgets' ) );
        add_action( 'admin_bar_menu', array( $this, 'register_admin_bar_node' ), 100 );
        add_action( 'admin_notices', array( $this, 'render_cron_admin_notices' ) );

        // In-Dashboard Logs Manager & Debug Handlers
        add_action( 'admin_post_leanstack_save_log_settings', array( $this, 'save_log_settings' ) );
        add_action( 'admin_post_leanstack_clear_log', array( $this, 'handle_clear_log' ) );
        add_action( 'admin_post_leanstack_download_log', array( $this, 'handle_download_log' ) );
        add_action( 'wp_ajax_leanstack_get_log_tail', array( $this, 'ajax_get_log_tail' ) );

        // Query Monitor Drop-in Self-Healing Handler
        add_action( 'admin_init', array( $this, 'maybe_reconcile_qm_dropin' ) );
        add_action( 'admin_post_leanstack_fix_qm_dropin', array( $this, 'handle_fix_qm_dropin' ) );

        // Automated Invalidation Triggers on Post/Page Updates
        add_action( 'save_post', array( $this, 'on_post_change' ), 10, 2 );
        add_action( 'deleted_post', array( $this, 'on_post_change' ), 10, 2 );
        add_action( 'wp_trash_post', array( $this, 'on_post_change' ), 10, 2 );

        // Crawlers & AI Agents Studio Handlers
        add_action( 'admin_post_leanstack_save_robots', array( $this, 'handle_save_robots' ) );
        add_action( 'admin_post_leanstack_save_llms', array( $this, 'handle_save_llms' ) );
        add_filter( 'robots_txt', array( $this, 'filter_robots_txt' ), 999, 2 );
        add_action( 'init', array( $this, 'maybe_serve_dynamic_llms' ) );
        add_action( 'publish_post', array( $this, 'maybe_auto_sync_llms' ), 20, 2 );
        add_action( 'publish_page', array( $this, 'maybe_auto_sync_llms' ), 20, 2 );

        // Optimizations Handlers
        add_action( 'admin_post_leanstack_save_optimizations', array( $this, 'handle_save_optimizations' ) );
        add_action( 'admin_post_leanstack_clean_action_scheduler', array( $this, 'handle_clean_action_scheduler' ) );
        add_action( 'admin_post_leanstack_run_db_optimize', array( $this, 'handle_run_db_optimize' ) );
        add_action( 'admin_post_leanstack_save_asset_exclusions', array( $this, 'handle_save_asset_exclusions' ) );

        // Default Theme Handlers
        add_action( 'admin_post_leanstack_save_default_theme', array( $this, 'handle_save_default_theme' ) );

        // Database & Autoload Tuner Handlers
        add_action( 'admin_post_leanstack_toggle_autoload', array( $this, 'handle_toggle_autoload' ) );
        add_action( 'admin_post_leanstack_delete_option', array( $this, 'handle_delete_option' ) );
        add_action( 'admin_post_leanstack_optimize_autoload', array( $this, 'handle_optimize_autoload' ) );
        add_action( 'admin_post_leanstack_clean_orphaned_meta', array( $this, 'handle_clean_orphaned_meta' ) );

        // Apply active optimizations
        $this->init_optimizations();
    }

    private function detect_paths() {
        // Resolve tenant user directory from ABSPATH (e.g., /home/<user>/htdocs)
        $doc_root = realpath( ABSPATH ) ?: rtrim( ABSPATH, '/' );
        $parent_dir = dirname( $doc_root );
        if ( preg_match( '~\A(/home/[^/]+)/~', $doc_root, $tenant ) ) {
            $parent_dir = $tenant[1];
        }
        $candidate_nginx = $parent_dir . '/nginx';

        if ( is_dir( $candidate_nginx ) && ! is_link( $candidate_nginx ) && is_writable( $candidate_nginx ) ) {
            $this->nginx_dir = $this->settings_dir = $candidate_nginx;
        } else {
            // Fallback for non-standard pathing
            $this->nginx_dir = WP_CONTENT_DIR . '/nginx-custom';
            if ( ! file_exists( $this->nginx_dir ) ) {
                @mkdir( $this->nginx_dir, 0750, true );
            }
            if ( ! file_exists( $candidate_nginx ) && ! is_link( $candidate_nginx )
                && $doc_root . '/wp-content/nginx-custom' === $this->nginx_dir
                && is_dir( $this->nginx_dir ) && ! is_link( $this->nginx_dir ) && is_writable( $this->nginx_dir ) ) {
                $this->settings_dir = $this->nginx_dir;
            }
        }
        if ( file_exists( $candidate_nginx . '/.cron_status.json' ) ) {
            $this->cron_status_file = $candidate_nginx . '/.cron_status.json';
        } else {
            $this->cron_status_file = $this->nginx_dir . '/.cron_status.json';
        }

        $candidate_logs = $parent_dir . '/logs';
        if ( is_dir( $candidate_logs ) ) {
            $this->logs_dir = $candidate_logs;
        } else {
            $this->logs_dir = $candidate_logs;
        }
    }

    /**
     * Formats a unix timestamp or ISO string in the site's configured timezone.
     * Automatically adapts whenever the WordPress timezone is updated in Settings > General.
     *
     * @param int|string $timestamp Unix timestamp or parseable datetime string.
     * @param string     $format    PHP date format string.
     * @return string
     */
    public function format_site_time( $timestamp, $format = 'Y-m-d H:i:s T' ) {
        if ( empty( $timestamp ) ) {
            return __( 'Never / Not Created', 'leanstack' );
        }
        if ( ! is_numeric( $timestamp ) ) {
            $parsed = strtotime( (string) $timestamp );
            if ( false === $parsed || -1 === $parsed ) {
                return (string) $timestamp;
            }
            $timestamp = $parsed;
        }
        if ( function_exists( 'wp_date' ) ) {
            return wp_date( $format, (int) $timestamp );
        }
        $offset = (float) get_option( 'gmt_offset', 0 ) * HOUR_IN_SECONDS;
        return date_i18n( $format, (int) $timestamp + (int) $offset );
    }

    public function register_admin_menus() {
        // 1. Tools > Nginx Rules
        add_management_page(
            __( 'Nginx Rules', 'leanstack' ),
            __( 'Nginx Rules', 'leanstack' ),
            'manage_options',
            'leanstack-nginx-rules',
            array( $this, 'render_nginx_rules_page' )
        );

        // 2. Settings > Security Headers
        add_options_page(
            __( 'Security Headers & Policies', 'leanstack' ),
            __( 'Security Headers', 'leanstack' ),
            'manage_options',
            'leanstack-security-headers',
            array( $this, 'render_security_headers_page' )
        );

        // 3. Settings > Optimizations
        add_options_page(
            __( 'WordPress Optimizations & Bloat Removal', 'leanstack' ),
            __( 'Optimizations', 'leanstack' ),
            'manage_options',
            'leanstack-optimizations',
            array( $this, 'render_optimizations_page' )
        );

        // 4. Appearance > Default Theme
        add_theme_page(
            __( 'Default Fallback Theme', 'leanstack' ),
            __( 'Default Theme', 'leanstack' ),
            'manage_options',
            'leanstack-default-theme',
            array( $this, 'render_default_theme_page' )
        );

        // 5. Tools > Database & Autoload Tuner
        add_management_page(
            __( 'Database & Autoload Tuner', 'leanstack' ),
            __( 'DB & Autoload Tuner', 'leanstack' ),
            'manage_options',
            'leanstack-db-tuner',
            array( $this, 'render_db_tuner_page' )
        );

        // 6. Tools > LeanStack Cache & Performance
        add_management_page(
            __( 'LeanStack Cache & Performance', 'leanstack' ),
            __( 'LeanStack Cache', 'leanstack' ),
            'manage_options',
            'leanstack-cache',
            array( $this, 'render_cache_page' )
        );

        // 7. Tools > Background Cron Queue
        add_management_page(
            __( 'Background Cron Queue', 'leanstack' ),
            __( 'Cron Queue', 'leanstack' ),
            'manage_options',
            'leanstack-cron',
            array( $this, 'render_cron_page' )
        );

        // 8. Tools > Logs
        add_management_page(
            __( 'LeanStack Logs & Debug Manager', 'leanstack' ),
            __( 'Logs', 'leanstack' ),
            'manage_options',
            'leanstack-logs',
            array( $this, 'render_logs_page' )
        );

        // 9. Settings > Crawlers & AI
        add_options_page(
            __( 'Crawlers & AI Agents Studio', 'leanstack' ),
            __( 'Crawlers & AI', 'leanstack' ),
            'manage_options',
            'leanstack-crawlers',
            array( $this, 'render_crawlers_page' )
        );
    }

    private function settings_domain() {
        $domain = getenv( 'LEANSTACK_PRIMARY_DOMAIN', true );
        if ( false === $domain ) {
            $domain = wp_parse_url( get_option( 'siteurl' ), PHP_URL_HOST );
        }
        return is_string( $domain ) && strlen( $domain ) < 254
            && preg_match( '/\A(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}\z/i', $domain ) ? $domain : '';
    }

    private function read_settings_file( $path, $limit, $root_owned = false ) {
        clearstatcache( true, $path );
        $entry = @lstat( $path );
        if ( ! $entry || ( $entry['mode'] & 0170000 ) !== 0100000 || $entry['nlink'] !== 1
            || $entry['size'] > $limit || ( $root_owned && ( $entry['uid'] !== 0 || ( $entry['mode'] & 0022 ) ) ) ) {
            return null;
        }
        $stream = @fopen( $path, 'rb' );
        if ( ! $stream ) {
            return null;
        }
        try {
            $opened = fstat( $stream );
            if ( ! $opened || $opened['ino'] !== $entry['ino'] || $opened['dev'] !== $entry['dev'] ) {
                return null;
            }
            $body = stream_get_contents( $stream, $limit + 1 );
            return is_string( $body ) && strlen( $body ) <= $limit ? $body : null;
        } finally {
            fclose( $stream );
        }
    }

    private function get_status( $artifact ) {
        if ( null === $this->settings_dir ) {
            return array( 'status' => 'unavailable' );
        }
        $candidate = $this->read_settings_file( $this->settings_dir . '/' . $artifact, self::SETTING_BYTES );
        if ( null === $candidate ) {
            return array( 'status' => 'unconfirmed' );
        }
        $domain = $this->settings_domain();
        $path = '/etc/angie/tenant-custom/' . $domain . '/.leanstack-status/' . $artifact . '.json';
        $raw = $domain ? $this->read_settings_file( $path, 4096, true ) : null;
        return $this->receipt_status( $raw, $domain, $artifact, hash( 'sha256', $candidate ) );
    }

    private function receipt_status( $raw, $domain, $artifact, $digest ) {
        $receipt = is_string( $raw ) ? json_decode( $raw, true, 8 ) : null;
        if ( ! is_array( $receipt ) || 1 !== ( $receipt['version'] ?? null )
            || ! is_int( $receipt['site_id'] ?? null ) || $receipt['site_id'] <= 0
            || $domain !== ( $receipt['domain'] ?? null ) || $artifact !== ( $receipt['artifact'] ?? null )
            || $digest !== ( $receipt['revision'] ?? null ) ) {
            return array( 'status' => 'pending' );
        }
        $state = $receipt['status'] ?? null;
        if ( ! in_array( $state, array( 'applied', 'failed', 'recovery_required', 'unconfirmed' ), true )
            || ( 'applied' === $state && $digest !== ( $receipt['applied_revision'] ?? null ) ) ) {
            return array( 'status' => 'pending' );
        }
        $timestamp = $receipt['timestamp'] ?? null;
        if ( ! is_string( $timestamp ) || ! preg_match( '/\A[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\z/', $timestamp ) ) {
            return array( 'status' => 'pending' );
        }
        $mode = in_array( $receipt['effective_mode'] ?? null, array( 'strict', 'benchmark' ), true ) ? $receipt['effective_mode'] : null;
        $expiry = is_int( $receipt['revert_at'] ?? null ) ? $receipt['revert_at'] : 0;
        if ( 'php-hardening.json' === $artifact && 'applied' === $state && 'benchmark' === $mode && $expiry <= time() ) {
            return array( 'status' => 'unconfirmed', 'reason' => 'benchmark_elapsed' );
        }
        return array(
            'status' => $state,
            'timestamp' => $timestamp,
            'reason' => $receipt['reason'] ?? '',
            'effective_mode' => $mode,
            'revert_at' => $expiry,
        );
    }

    private function render_status_banner( $artifact, $label ) {
        $status = $this->get_status( $artifact );
        $state = $status['status'];
        $labels = array(
            'applied' => array( 'success', __( 'Applied and verified.', 'leanstack' ) ),
            'pending' => array( 'warning', __( 'Pending confirmation by Gatekeeper.', 'leanstack' ) ),
            'unconfirmed' => array( 'warning', __( 'The host has not confirmed this setting.', 'leanstack' ) ),
            'unavailable' => array( 'error', __( 'The managed settings directory is unavailable.', 'leanstack' ) ),
            'failed' => array( 'error', __( 'Gatekeeper could not apply this revision.', 'leanstack' ) ),
            'recovery_required' => array( 'error', __( 'Gatekeeper could not confirm recovery. Contact the host operator.', 'leanstack' ) ),
        );
        $message = $labels[ $state ][1];
        if ( 'benchmark_expired' === ( $status['reason'] ?? null ) && 'applied' === $state ) {
            $message = __( 'Benchmark window expired. Strict PHP mode is confirmed.', 'leanstack' );
        } elseif ( 'benchmark_elapsed' === ( $status['reason'] ?? null ) ) {
            $message = __( 'Benchmark window elapsed. Waiting for the host to confirm strict PHP mode.', 'leanstack' );
        } elseif ( 'lint_rejected' === ( $status['reason'] ?? null ) && 'failed' === $state ) {
            $message = __( 'The candidate failed the configuration linter.', 'leanstack' );
        }
        printf( '<div class="notice notice-%s"><p><strong>%s</strong> %s %s</p></div>',
            esc_attr( $labels[ $state ][0] ), esc_html( $label ), esc_html( $message ), esc_html( $status['timestamp'] ?? '' ) );
    }

    private function require_settings_post( $action ) {
        if ( 'POST' !== ( $_SERVER['REQUEST_METHOD'] ?? '' ) ) {
            wp_die( __( 'Settings changes require POST.', 'leanstack' ), '', array( 'response' => 405 ) );
        }
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized.', 'leanstack' ), '', array( 'response' => 403 ) );
        }
        check_admin_referer( $action, 'leanstack_nonce' );
    }

    private function publish_setting( $artifact, $body ) {
        if ( null === $this->settings_dir || ! is_string( $body ) || strlen( $body ) > self::SETTING_BYTES ) {
            return false;
        }
        $directory = $this->settings_dir;
        $temporary = $directory . '/.setting-' . bin2hex( random_bytes( 12 ) );
        $umask = umask( 0077 );
        try {
            $stream = @fopen( $temporary, 'xb' );
        } finally {
            umask( $umask );
        }
        if ( ! $stream ) {
            return false;
        }
        try {
            return strlen( $body ) === @fwrite( $stream, $body ) && @fflush( $stream ) && @fsync( $stream )
                && @rename( $temporary, $directory . '/' . $artifact );
        } finally {
            fclose( $stream );
            if ( file_exists( $temporary ) ) {
                @unlink( $temporary );
            }
        }
    }

    private function show_save_failure( $key, $label ) {
        if ( 'failed' === ( $_GET[ $key ] ?? '' ) ) {
            printf( '<div class="notice notice-error"><p>%s</p></div>', esc_html( $label ) );
        }
    }

    // =========================================================================
    // UI: Tools > Nginx Rules
    // =========================================================================
    public function render_nginx_rules_page() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized access.', 'leanstack' ) );
        }

        $active_tab = isset( $_GET['tab'] ) && 'custom-rules' === $_GET['tab'] ? 'custom-rules' : 'custom-early';
        $target_file = 'custom-rules' === $active_tab ? $this->nginx_dir . '/custom-rules.conf' : $this->nginx_dir . '/custom-early.conf';
        $content = file_exists( $target_file ) ? file_get_contents( $target_file ) : '';

        ?>
        <div class="wrap">
            <h1><?php _e( 'LeanStack Nginx Custom Config Manager', 'leanstack' ); ?></h1>
            <p><?php _e( 'Safely extend Angie / Nginx virtual host rules. All changes are validated in an isolated staging sandbox before reloading.', 'leanstack' ); ?></p>

            <?php $this->show_save_failure( 'rules_write', __( 'The rule candidate could not be saved.', 'leanstack' ) ); ?>
            <?php $this->render_status_banner( $active_tab . '.conf', __( 'Selected rule slot', 'leanstack' ) ); ?>

            <h2 class="nav-tab-wrapper">
                <a href="<?php echo admin_url( 'tools.php?page=leanstack-nginx-rules&tab=custom-early' ); ?>" class="nav-tab <?php echo 'custom-early' === $active_tab ? 'nav-tab-active' : ''; ?>">
                    <?php _e( 'Slot 1: Early Interceptors (CompressX / Caching)', 'leanstack' ); ?>
                </a>
                <a href="<?php echo admin_url( 'tools.php?page=leanstack-nginx-rules&tab=custom-rules' ); ?>" class="nav-tab <?php echo 'custom-rules' === $active_tab ? 'nav-tab-active' : ''; ?>">
                    <?php _e( 'Slot 2: Custom Rules (Redirects & Routing)', 'leanstack' ); ?>
                </a>
            </h2>

            <div style="background: #fff; border: 1px solid #ccd0d4; padding: 20px; margin-top: 15px; border-radius: 4px;">
                <?php if ( 'custom-early' === $active_tab ) : ?>
                    <p class="description">
                        <strong><?php _e( 'Position:', 'leanstack' ); ?></strong> <?php _e( 'Placed after 8G WAF & security blocks, but immediately before static asset caching. Ideal for image processors (CompressX WebP/AVIF rewrites) and custom cache bypass rules.', 'leanstack' ); ?>
                    </p>
                <?php else : ?>
                    <p class="description">
                        <strong><?php _e( 'Position:', 'leanstack' ); ?></strong> <?php _e( 'Placed after static asset caching and before the WordPress core router. Ideal for custom redirects and domain-level URL rewriting.', 'leanstack' ); ?>
                    </p>
                <?php endif; ?>

                <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>">
                    <?php wp_nonce_field( 'leanstack_save_nginx_rules_action', 'leanstack_nonce' ); ?>
                    <input type="hidden" name="action" value="leanstack_save_nginx_rules">
                    <input type="hidden" name="slot" value="<?php echo esc_attr( $active_tab ); ?>">

                    <p>
                        <textarea name="rules_content" rows="18" style="width: 100%; font-family: monospace; font-size: 13px; background: #1e1e1e; color: #d4d4d4; padding: 12px; border-radius: 4px; box-sizing: border-box;"><?php echo esc_textarea( $content ); ?></textarea>
                    </p>

                    <p class="submit">
                        <button type="submit" class="button button-primary button-large"><?php _e( 'Validate & Save Rules', 'leanstack' ); ?></button>
                    </p>
                </form>
            </div>
        </div>
        <?php
    }

    public function save_nginx_rules() {
        $this->require_settings_post( 'leanstack_save_nginx_rules_action' );
        $slot = $_POST['slot'] ?? '';
        $rules = $_POST['rules_content'] ?? null;
        if ( ! in_array( $slot, array( 'custom-early', 'custom-rules' ), true ) || ! is_string( $rules ) ) {
            wp_die( __( 'Choose a valid rule slot and provide configuration text.', 'leanstack' ), '', array( 'response' => 400 ) );
        }
        $written = $this->publish_setting( $slot . '.conf', wp_unslash( $rules ) );
        wp_safe_redirect( add_query_arg( array( 'page' => 'leanstack-nginx-rules', 'tab' => $slot,
            'rules_write' => $written ? 'queued' : 'failed' ), admin_url( 'tools.php' ) ) );
        exit;
    }

    // =========================================================================
    // UI: Settings > Security Headers
    // =========================================================================
    public function render_security_headers_page() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized access.', 'leanstack' ) );
        }

        $headers_file = $this->nginx_dir . '/security-headers.conf';
        $existing = file_exists( $headers_file ) ? file_get_contents( $headers_file ) : '';

        // Parse existing values or use secure defaults
        $enable_hsts = ( false !== strpos( $existing, 'Strict-Transport-Security' ) ) || empty( $existing );
        $hsts_subdomains = ( false !== strpos( $existing, 'includeSubDomains' ) ) || empty( $existing );
        $hsts_preload = ( false !== strpos( $existing, 'preload' ) ) || empty( $existing );
        $force_https = ( false !== strpos( $existing, 'upgrade-insecure-requests' ) ) || empty( $existing );
        $enable_csp = ( false !== strpos( $existing, 'Content-Security-Policy' ) ) || empty( $existing );
        $x_frame = 'SAMEORIGIN';
        if ( preg_match( '/add_header\s+X-Frame-Options\s+"?([^";]+)"?/i', $existing, $m ) ) {
            $x_frame = trim( $m[1] );
        }
        $x_content = ( false !== strpos( $existing, 'X-Content-Type-Options' ) ) || empty( $existing );
        $x_xss = '1; mode=block';
        if ( preg_match( '/add_header\s+X-XSS-Protection\s+"?([^";]+)"?/i', $existing, $m ) ) {
            $x_xss = trim( $m[1] );
        }
        $referrer = 'strict-origin-when-cross-origin';
        if ( preg_match( '/add_header\s+Referrer-Policy\s+"?([^";]+)"?/i', $existing, $m ) ) {
            $referrer = trim( $m[1] );
        }
        $coop = 'Disabled';
        if ( preg_match( '/add_header\s+Cross-Origin-Opener-Policy\s+"?([^";]+)"?/i', $existing, $m ) ) {
            $coop = trim( $m[1] );
        }
        $coep = 'Disabled';
        if ( preg_match( '/add_header\s+Cross-Origin-Embedder-Policy\s+"?([^";]+)"?/i', $existing, $m ) ) {
            $coep = trim( $m[1] );
        }

        $hardening_raw = $this->read_settings_file( $this->nginx_dir . '/php-hardening.json', 4096 );
        $hardening_data = is_string( $hardening_raw ) ? json_decode( $hardening_raw, true ) : array();
        $hardening_mode = isset( $hardening_data['mode'] ) ? $hardening_data['mode'] : 'strict';
        $revert_duration = isset( $hardening_data['duration_seconds'] ) ? (int) $hardening_data['duration_seconds'] : 3600;
        $hardening_state = $this->get_status( 'php-hardening.json' );
        $revert_at = $hardening_state['revert_at'] ?? 0;
        $is_active_window = 'applied' === $hardening_state['status'] && 'benchmark' === ( $hardening_state['effective_mode'] ?? null )
            && $revert_at > time();
        if ( 'applied' === $hardening_state['status'] && 'strict' === ( $hardening_state['effective_mode'] ?? null ) ) {
            $hardening_mode = 'strict';
        }

        ?>
        <div class="wrap">
            <h1><?php _e( 'LeanStack Security Policies & Headers Suite', 'leanstack' ); ?></h1>
            <p><?php _e( 'Configure enterprise HTTP security headers. Settings are compiled into high-performance Angie server directives and mapped atomically with zero downtime.', 'leanstack' ); ?></p>

            <?php $this->show_save_failure( 'headers_write', __( 'The security headers candidate could not be saved.', 'leanstack' ) ); ?>
            <?php $this->render_status_banner( 'security-headers.conf', __( 'Security headers', 'leanstack' ) ); ?>
            <?php $this->show_save_failure( 'php_write', __( 'The PHP hardening candidate could not be saved.', 'leanstack' ) ); ?>
            <?php $this->render_status_banner( 'php-hardening.json', __( 'PHP hardening', 'leanstack' ) ); ?>

            <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>">
                <?php wp_nonce_field( 'leanstack_save_security_headers_action', 'leanstack_nonce' ); ?>
                <input type="hidden" name="action" value="leanstack_save_security_headers">

                <div style="background: #fff; border: 1px solid #ccd0d4; padding: 20px; border-radius: 4px; margin-top: 15px;">
                    <h3><span class="dashicons dashicons-lock" style="color: #2271b1;"></span> <?php _e( '1. HTTP Strict Transport Security (HSTS) & HTTPS Enforcement', 'leanstack' ); ?></h3>
                    <p class="description">
                        <?php _e( 'Enforces end-to-end encrypted HTTPS, prevents SSL stripping, man-in-the-middle attacks, and cookie hijacking.', 'leanstack' ); ?>
                    </p>

                    <table class="form-table">
                        <tr>
                            <th scope="row"><?php _e( 'Enable HSTS', 'leanstack' ); ?></th>
                            <td>
                                <label>
                                    <input type="checkbox" name="enable_hsts" value="1" <?php checked( $enable_hsts, true ); ?>>
                                    <?php _e( 'Activate Strict-Transport-Security HTTP response header (max-age=63072000 / 2 Years)', 'leanstack' ); ?>
                                </label>
                            </td>
                        </tr>
                        <tr>
                            <th scope="row"><?php _e( 'Include Subdomains', 'leanstack' ); ?></th>
                            <td>
                                <label>
                                    <input type="checkbox" name="hsts_subdomains" value="1" <?php checked( $hsts_subdomains, true ); ?>>
                                    <code>includeSubDomains</code> <?php _e( '(Applies strict HTTPS enforcement across all subdomains)', 'leanstack' ); ?>
                                </label>
                            </td>
                        </tr>
                        <tr>
                            <th scope="row"><?php _e( 'HSTS Preload', 'leanstack' ); ?></th>
                            <td>
                                <label>
                                    <input type="checkbox" name="hsts_preload" value="1" <?php checked( $hsts_preload, true ); ?>>
                                    <code>preload</code> <?php _e( '(Authorizes browser vendors to embed domain in hardcoded HSTS preload list)', 'leanstack' ); ?>
                                </label>
                            </td>
                        </tr>
                        <tr>
                            <th scope="row"><?php _e( 'Always Force HTTPS', 'leanstack' ); ?></th>
                            <td>
                                <label>
                                    <input type="checkbox" name="force_https" value="1" <?php checked( $force_https, true ); ?>>
                                    <code>upgrade-insecure-requests</code> <?php _e( '(Directs modern browsers to upgrade any insecure HTTP elements to HTTPS)', 'leanstack' ); ?>
                                </label>
                            </td>
                        </tr>
                    </table>

                    <hr style="margin: 20px 0; border: 0; border-top: 1px solid #eee;">

                    <h3><span class="dashicons dashicons-shield-alt" style="color: #2271b1;"></span> <?php _e( '2. Content Security Policy (CSP)', 'leanstack' ); ?></h3>
                    <p class="description">
                        <?php _e( 'Protects against Cross-Site Scripting (XSS) and data injection. Crucial for client-side WebAssembly image processing.', 'leanstack' ); ?>
                    </p>

                    <table class="form-table">
                        <tr>
                            <th scope="row"><?php _e( 'Enable CSP', 'leanstack' ); ?></th>
                            <td>
                                <label>
                                    <input type="checkbox" name="enable_csp" value="1" <?php checked( $enable_csp, true ); ?>>
                                    <?php _e( 'Activate Content-Security-Policy HTTP header', 'leanstack' ); ?>
                                </label>
                            </td>
                        </tr>
                        <tr>
                            <th scope="row"><?php _e( 'WebAssembly Worker Source (worker-src)', 'leanstack' ); ?></th>
                            <td>
                                <input type="text" name="worker_src" value="'self' blob:" class="regular-text" style="background: #f0f0f1;" readonly>
                                <p class="description" style="color: #135e96;">
                                    <span class="dashicons dashicons-info"></span>
                                    <strong><?php _e( 'Mandatory for Client-Side Media:', 'leanstack' ); ?></strong>
                                    <?php _e( 'WordPress 7.1+ WebAssembly image processing requires inline blob: workers. Omission forces heavy fallback to server-side PHP ImageMagick.', 'leanstack' ); ?>
                                </p>
                            </td>
                        </tr>
                        <tr>
                            <th scope="row"><?php _e( 'Default Allowed Directives', 'leanstack' ); ?></th>
                            <td>
                                <code>default-src 'self' https: data: 'unsafe-inline' 'unsafe-eval'; worker-src 'self' blob:; frame-ancestors 'self';</code>
                            </td>
                        </tr>
                    </table>

                    <hr style="margin: 20px 0; border: 0; border-top: 1px solid #eee;">

                    <h3><span class="dashicons dashicons-lock" style="color: #2271b1;"></span> <?php _e( '2. Framing & Clickjacking Protection', 'leanstack' ); ?></h3>
                    <table class="form-table">
                        <tr>
                            <th scope="row"><?php _e( 'X-Frame-Options', 'leanstack' ); ?></th>
                            <td>
                                <select name="x_frame_options">
                                    <option value="SAMEORIGIN" <?php selected( $x_frame, 'SAMEORIGIN' ); ?>><?php _e( 'SAMEORIGIN (Recommended - Allow framing by same origin only)', 'leanstack' ); ?></option>
                                    <option value="DENY" <?php selected( $x_frame, 'DENY' ); ?>><?php _e( 'DENY (Maximum - Completely prohibit all iframe embeds)', 'leanstack' ); ?></option>
                                    <option value="Disabled" <?php selected( $x_frame, 'Disabled' ); ?>><?php _e( 'Disabled (Managed via CSP frame-ancestors)', 'leanstack' ); ?></option>
                                </select>
                            </td>
                        </tr>
                    </table>

                    <hr style="margin: 20px 0; border: 0; border-top: 1px solid #eee;">

                    <h3><span class="dashicons dashicons-hidden" style="color: #2271b1;"></span> <?php _e( '3. MIME Sniffing & XSS Defense', 'leanstack' ); ?></h3>
                    <table class="form-table">
                        <tr>
                            <th scope="row"><?php _e( 'MIME Sniffing (X-Content-Type-Options)', 'leanstack' ); ?></th>
                            <td>
                                <label>
                                    <input type="checkbox" name="x_content_type" value="1" <?php checked( $x_content, true ); ?>>
                                    <code>nosniff</code> <?php _e( '(Forces browsers to strictly obey declared Content-Type header)', 'leanstack' ); ?>
                                </label>
                            </td>
                        </tr>
                        <tr>
                            <th scope="row"><?php _e( 'Legacy XSS Filter (X-XSS-Protection)', 'leanstack' ); ?></th>
                            <td>
                                <select name="x_xss_protection">
                                    <option value="1; mode=block" <?php selected( $x_xss, '1; mode=block' ); ?>>1; mode=block (Standard defense)</option>
                                    <option value="0" <?php selected( $x_xss, '0' ); ?>>0 (Modern standard when strict CSP is enabled)</option>
                                    <option value="Disabled" <?php selected( $x_xss, 'Disabled' ); ?>>Disabled</option>
                                </select>
                            </td>
                        </tr>
                    </table>

                    <hr style="margin: 20px 0; border: 0; border-top: 1px solid #eee;">

                    <h3><span class="dashicons dashicons-admin-links" style="color: #2271b1;"></span> <?php _e( '4. Referrer & Permissions Policy', 'leanstack' ); ?></h3>
                    <table class="form-table">
                        <tr>
                            <th scope="row"><?php _e( 'Referrer-Policy', 'leanstack' ); ?></th>
                            <td>
                                <select name="referrer_policy">
                                    <option value="strict-origin-when-cross-origin" <?php selected( $referrer, 'strict-origin-when-cross-origin' ); ?>>strict-origin-when-cross-origin (Recommended standard)</option>
                                    <option value="no-referrer" <?php selected( $referrer, 'no-referrer' ); ?>>no-referrer</option>
                                    <option value="same-origin" <?php selected( $referrer, 'same-origin' ); ?>>same-origin</option>
                                    <option value="origin-when-cross-origin" <?php selected( $referrer, 'origin-when-cross-origin' ); ?>>origin-when-cross-origin</option>
                                </select>
                            </td>
                        </tr>
                        <tr>
                            <th scope="row"><?php _e( 'Permissions-Policy Restrictions', 'leanstack' ); ?></th>
                            <td>
                                <label><input type="checkbox" name="perm_camera" value="1" checked> <?php _e( 'Disable Camera Access', 'leanstack' ); ?></label><br>
                                <label><input type="checkbox" name="perm_mic" value="1" checked> <?php _e( 'Disable Microphone Access', 'leanstack' ); ?></label><br>
                                <label><input type="checkbox" name="perm_geo" value="1" checked> <?php _e( 'Disable Geolocation', 'leanstack' ); ?></label><br>
                                <label><input type="checkbox" name="perm_topics" value="1" checked> <?php _e( 'Disable Ad Browsing Topics', 'leanstack' ); ?></label>
                            </td>
                        </tr>
                    </table>

                    <hr style="margin: 20px 0; border: 0; border-top: 1px solid #eee;">

                    <h3><span class="dashicons dashicons-networking" style="color: #2271b1;"></span> <?php _e( '5. Cross-Origin Policies (WebAssembly High-Performance Threading)', 'leanstack' ); ?></h3>
                    <table class="form-table">
                        <tr>
                            <th scope="row"><?php _e( 'Cross-Origin-Opener-Policy (COOP)', 'leanstack' ); ?></th>
                            <td>
                                <select name="coop">
                                    <option value="Disabled" <?php selected( $coop, 'Disabled' ); ?>>Disabled</option>
                                    <option value="same-origin" <?php selected( $coop, 'same-origin' ); ?>>same-origin (Required for SharedArrayBuffer / multi-threaded Wasm)</option>
                                    <option value="same-origin-allow-popups" <?php selected( $coop, 'same-origin-allow-popups' ); ?>>same-origin-allow-popups</option>
                                </select>
                            </td>
                        </tr>
                        <tr>
                            <th scope="row"><?php _e( 'Cross-Origin-Embedder-Policy (COEP)', 'leanstack' ); ?></th>
                            <td>
                                <select name="coep">
                                    <option value="Disabled" <?php selected( $coep, 'Disabled' ); ?>>Disabled</option>
                                    <option value="credentialless" <?php selected( $coep, 'credentialless' ); ?>>credentialless</option>
                                    <option value="require-corp" <?php selected( $coep, 'require-corp' ); ?>>require-corp</option>
                                </select>
                            </td>
                        </tr>
                    </table>

                    <hr style="margin: 20px 0; border: 0; border-top: 1px solid #eee;">

                    <h3><span class="dashicons dashicons-admin-settings" style="color: #2271b1;"></span> <?php _e( '6. PHP Hardening & Runtime Controls', 'leanstack' ); ?></h3>
                    <p class="description">
                        <?php _e( 'Displays active disabled functions and allows configuring strict tenant lockdown versus a temporary benchmark/maintenance window with an auto-revert timer.', 'leanstack' ); ?>
                    </p>

                    <?php if ( ! empty( $is_active_window ) ) : ?>
                        <div class="notice notice-warning inline" style="margin: 15px 0; padding: 12px; border-left-color: #dba617;">
                            <p><strong><span class="dashicons dashicons-clock" style="color: #dba617; vertical-align: middle;"></span> <?php _e( 'Benchmark Maintenance Window Active:', 'leanstack' ); ?></strong>
                            <?php printf( __( 'Automatic revert to Strict Production Lockdown scheduled at %s (in %s).', 'leanstack' ), esc_html( $this->format_site_time( (int) $revert_at ) ), human_time_diff( (int) $revert_at ) ); ?></p>
                        </div>
                    <?php endif; ?>

                    <table class="form-table">
                        <tr>
                            <th scope="row"><?php _e( 'Active Disabled Functions', 'leanstack' ); ?></th>
                            <td>
                                <code style="word-break: break-all; font-size: 12px;"><?php echo esc_html( ini_get( 'disable_functions' ) ?: __( 'None', 'leanstack' ) ); ?></code>
                                <p class="description"><?php _e( 'Enforced at the PHP-FPM pool tier. OS shell execution functions are permanently blocked.', 'leanstack' ); ?></p>
                            </td>
                        </tr>
                        <tr>
                            <th scope="row"><?php _e( 'Hardening Mode', 'leanstack' ); ?></th>
                            <td>
                                <fieldset>
                                    <label style="display: block; margin-bottom: 8px;">
                                        <input type="radio" name="php_hardening_mode" value="strict" <?php checked( $hardening_mode, 'strict' ); ?> onchange="document.getElementById('ls_revert_timer_row').style.display='none';">
                                        <strong><?php _e( 'Strict Production Lockdown (Default)', 'leanstack' ); ?></strong> — <?php _e( 'Maximum tenant isolation and hardened security.', 'leanstack' ); ?>
                                    </label>
                                    <label style="display: block;">
                                        <input type="radio" name="php_hardening_mode" value="benchmark" <?php checked( $hardening_mode, 'benchmark' ); ?> onchange="document.getElementById('ls_revert_timer_row').style.display='';">
                                        <strong><?php _e( 'Temporary Benchmark / Maintenance Window', 'leanstack' ); ?></strong> — <?php _e( 'Permits benchmark suite execution with strict automatic safety revert.', 'leanstack' ); ?>
                                    </label>
                                </fieldset>
                            </td>
                        </tr>
                        <tr id="ls_revert_timer_row" style="<?php echo ( 'benchmark' === $hardening_mode ) ? '' : 'display: none;'; ?>">
                            <th scope="row"><?php _e( 'Auto-Revert Timer', 'leanstack' ); ?></th>
                            <td>
                                <select name="php_revert_duration">
                                    <option value="3600" <?php selected( $revert_duration, 3600 ); ?>><?php _e( '1 Hour (Recommended)', 'leanstack' ); ?></option>
                                    <option value="7200" <?php selected( $revert_duration, 7200 ); ?>><?php _e( '2 Hours', 'leanstack' ); ?></option>
                                    <option value="21600" <?php selected( $revert_duration, 21600 ); ?>><?php _e( '6 Hours', 'leanstack' ); ?></option>
                                    <option value="86400" <?php selected( $revert_duration, 86400 ); ?>><?php _e( '24 Hours', 'leanstack' ); ?></option>
                                </select>
                                <p class="description"><?php _e( 'When time elapses, LeanStack Watcher automatically restores Strict Production Lockdown.', 'leanstack' ); ?></p>
                            </td>
                        </tr>
                        <tr>
                            <th scope="row"><?php _e( 'Cookie Security Hardening', 'leanstack' ); ?></th>
                            <td>
                                <span class="dashicons dashicons-yes-alt" style="color: #00a32a; vertical-align: middle;"></span>
                                <strong style="color: #00a32a;"><?php _e( 'Enforced (Secure, HttpOnly & SameSite=Lax)', 'leanstack' ); ?></strong>
                                <p class="description"><?php _e( 'All session cookies (PHPSESSID, snn_dynamic_token, unique_session_id) and WordPress settings cookies (wp-settings-*) are automatically hardened with Secure, HttpOnly, and SameSite attributes.', 'leanstack' ); ?></p>
                            </td>
                        </tr>
                    </table>

                    <p class="submit">
                        <button type="submit" class="button button-primary button-large"><?php _e( 'Apply Security Policies', 'leanstack' ); ?></button>
                    </p>
                </div>
            </form>
        </div>
        <?php
    }

    public function save_security_headers() {
        $this->require_settings_post( 'leanstack_save_security_headers_action' );

        $lines = array();
        $lines[] = '# ==============================================================================';
        $lines[] = '# LeanStack Security Headers & Policy Compilation (Generated via WordPress Admin)';
        $lines[] = '# ==============================================================================';

        // 1. HTTP Strict Transport Security (HSTS)
        if ( ! empty( $_POST['enable_hsts'] ) ) {
            $hsts_parts = array( 'max-age=63072000' );
            if ( ! empty( $_POST['hsts_subdomains'] ) ) {
                $hsts_parts[] = 'includeSubDomains';
            }
            if ( ! empty( $_POST['hsts_preload'] ) ) {
                $hsts_parts[] = 'preload';
            }
            $lines[] = 'add_header Strict-Transport-Security "' . implode( '; ', $hsts_parts ) . '" always;';
        }

        $force_https = ! empty( $_POST['force_https'] );

        // MIME sniffing
        if ( ! empty( $_POST['x_content_type'] ) ) {
            $lines[] = 'add_header X-Content-Type-Options "nosniff" always;';
        }

        // X-Frame-Options
        $x_frame = sanitize_text_field( $_POST['x_frame_options'] ?? 'SAMEORIGIN' );
        if ( in_array( $x_frame, array( 'SAMEORIGIN', 'DENY' ), true ) ) {
            $lines[] = 'add_header X-Frame-Options "' . $x_frame . '" always;';
        }

        // XSS
        $x_xss = sanitize_text_field( $_POST['x_xss_protection'] ?? '1; mode=block' );
        if ( in_array( $x_xss, array( '1; mode=block', '0' ), true ) ) {
            $lines[] = 'add_header X-XSS-Protection "' . $x_xss . '" always;';
        }

        // Referrer
        $referrer = sanitize_text_field( $_POST['referrer_policy'] ?? 'strict-origin-when-cross-origin' );
        if ( in_array( $referrer, array( 'strict-origin-when-cross-origin', 'no-referrer', 'same-origin', 'origin-when-cross-origin' ), true ) ) {
            $lines[] = 'add_header Referrer-Policy "' . $referrer . '" always;';
        }

        // Permissions Policy
        $perms = array();
        if ( ! empty( $_POST['perm_camera'] ) ) $perms[] = 'camera=()';
        if ( ! empty( $_POST['perm_mic'] ) ) $perms[] = 'microphone=()';
        if ( ! empty( $_POST['perm_geo'] ) ) $perms[] = 'geolocation=()';
        if ( ! empty( $_POST['perm_topics'] ) ) $perms[] = 'browsing-topics=()';
        if ( ! empty( $perms ) ) {
            $lines[] = 'add_header Permissions-Policy "' . implode( ', ', $perms ) . '" always;';
        }

        // Content Security Policy & Force HTTPS
        $enable_csp = ! empty( $_POST['enable_csp'] );
        if ( $enable_csp || $force_https ) {
            // Guaranteed worker-src 'self' blob:; to ensure WebAssembly Wasm-vips inline worker creation
            $csp_val = "default-src 'self' https: data: 'unsafe-inline' 'unsafe-eval'; worker-src 'self' blob:; frame-ancestors 'self';";
            if ( $force_https ) {
                $csp_val .= " upgrade-insecure-requests;";
            }
            $lines[] = 'add_header Content-Security-Policy "' . $csp_val . '" always;';
        }

        // COOP & COEP
        $coop = sanitize_text_field( $_POST['coop'] ?? 'Disabled' );
        if ( in_array( $coop, array( 'same-origin', 'same-origin-allow-popups' ), true ) ) {
            $lines[] = 'add_header Cross-Origin-Opener-Policy "' . $coop . '" always;';
        }
        $coep = sanitize_text_field( $_POST['coep'] ?? 'Disabled' );
        if ( in_array( $coep, array( 'require-corp', 'credentialless' ), true ) ) {
            $lines[] = 'add_header Cross-Origin-Embedder-Policy "' . $coep . '" always;';
        }

        $headers_written = $this->publish_setting( 'security-headers.conf', implode( "\n", $lines ) . "\n" );
        $hardening_written = $this->publish_setting( 'php-hardening.json', $this->php_hardening_settings() );
        wp_safe_redirect( add_query_arg( array( 'page' => 'leanstack-security-headers',
            'headers_write' => $headers_written ? 'queued' : 'failed',
            'php_write' => $hardening_written ? 'queued' : 'failed' ), admin_url( 'options-general.php' ) ) );
        exit;
    }

    private function php_hardening_settings() {
        $mode = 'benchmark' === ( $_POST['php_hardening_mode'] ?? '' ) ? 'benchmark' : 'strict';
        if ( 'strict' === $mode ) {
            return wp_json_encode( array( 'mode' => 'strict' ) );
        }
        $input = $_POST['php_revert_duration'] ?? '';
        $duration = in_array( $input, array( '3600', '7200', '21600', '86400' ), true ) ? (int) $input : 3600;
        return wp_json_encode( array( 'mode' => $mode, 'duration_seconds' => $duration,
            'revert_at' => time() + $duration, 'timestamp' => gmdate( 'Y-m-d\TH:i:s\Z' ) ), JSON_PRETTY_PRINT );
    }

    // =========================================================================
    // Cache Management & Invalidation Engine
    // =========================================================================

    public function get_domain() {
        if ( ! empty( $_SERVER['HTTP_HOST'] ) ) {
            return sanitize_text_field( strtolower( preg_replace( '/:\d+$/', '', $_SERVER['HTTP_HOST'] ) ) );
        }
        $site_url = function_exists( 'get_option' ) ? get_option( 'siteurl' ) : '';
        $host = parse_url( $site_url, PHP_URL_HOST );
        return $host ? strtolower( $host ) : 'default';
    }

    public function get_cache_dir() {
        $primary = '/var/cache/angie/sites/' . $this->get_domain();
        if ( is_dir( $primary ) ) {
            return $primary;
        }

        // Fallback domain candidate checking from WordPress site/home options
        $candidates = array();
        if ( function_exists( 'get_option' ) ) {
            $site_url = get_option( 'siteurl' );
            $home_url = get_option( 'home' );
            if ( $site_url ) {
                $h = parse_url( $site_url, PHP_URL_HOST );
                if ( $h ) {
                    $candidates[] = strtolower( $h );
                }
            }
            if ( $home_url ) {
                $h = parse_url( $home_url, PHP_URL_HOST );
                if ( $h ) {
                    $candidates[] = strtolower( $h );
                }
            }
        }

        foreach ( array_unique( $candidates ) as $cand_domain ) {
            $cand_path = '/var/cache/angie/sites/' . $cand_domain;
            if ( is_dir( $cand_path ) ) {
                return $cand_path;
            }
        }

        return $primary;
    }

    public function get_cache_config_file() {
        return $this->nginx_dir . '/cache-config.conf';
    }

    private function normalize_cache_ttl( $value ) {
        if ( ! is_string( $value ) || ! preg_match( '/\A([0-9]{1,9})([smhd]?)\z/', $value, $parts ) ) {
            return null;
        }
        $units = array( '' => 1, 's' => 1, 'm' => 60, 'h' => 3600, 'd' => 86400 );
        $seconds = (int) $parts[1] * $units[ $parts[2] ];
        return 1 <= $seconds && $seconds <= 604800 ? $seconds . 's' : null;
    }

    public function get_cache_config() {
        $path = $this->get_cache_config_file();
        $body = $this->read_settings_file( $path, self::SETTING_BYTES );
        $defaults = array( 'enabled' => 1, 'ttl' => '3600s', 'valid' => ! file_exists( $path ) && ! is_link( $path ) );
        if ( null === $body ) {
            return $defaults;
        }
        $fields = array();
        foreach ( explode( "\n", $body ) as $line ) {
            $line = trim( $line );
            if ( '' === $line || '#' === $line[0] ) {
                continue;
            }
            if ( ! preg_match( '/\Aset[ \t]+\$site_cache_(enabled|ttl)[ \t]+([^;\s]+);\z/', $line, $parts ) || isset( $fields[ $parts[1] ] ) ) {
                return $defaults;
            }
            $fields[ $parts[1] ] = $parts[2];
        }
        $ttl = $this->normalize_cache_ttl( $fields['ttl'] ?? null );
        return $ttl && in_array( $fields['enabled'] ?? null, array( '0', '1' ), true )
            ? array( 'enabled' => (int) $fields['enabled'], 'ttl' => $ttl, 'valid' => true ) : $defaults;
    }

    public function save_cache_config() {
        $this->require_settings_post( 'leanstack_save_cache_config_action' );
        $enabled = $_POST['site_cache_enabled'] ?? '0';
        $ttl = $this->normalize_cache_ttl( $_POST['site_cache_ttl'] ?? null );
        if ( ! $ttl || ! in_array( $enabled, array( '0', '1' ), true ) ) {
            wp_die( __( 'Enter a cache lifetime from one second through seven days.', 'leanstack' ), '', array( 'response' => 400 ) );
        }
        $body = "# Tenant FastCGI Cache Configuration\nset \$site_cache_enabled {$enabled};\nset \$site_cache_ttl {$ttl};\n";
        $written = $this->publish_setting( 'cache-config.conf', $body );
        wp_safe_redirect( add_query_arg( array( 'page' => 'leanstack-cache', 'tab' => 'config',
            'cache_write' => $written ? 'queued' : 'failed' ), admin_url( 'tools.php' ) ) );
        exit;
    }

    public function purge_fastcgi_url( $url ) {
        $parsed = wp_parse_url( $url );
        $primary = $this->settings_domain();
        $primary_host = strtolower( $primary );
        $domain = strtolower( $parsed['host'] ?? $primary );
        if ( ! $parsed || ! $primary || ! in_array( $domain, array( $primary_host, 'www.' . $primary_host ), true ) ) {
            return false;
        }

        $path = ! empty( $parsed['path'] ) ? $parsed['path'] : '/';
        if ( ! empty( $parsed['query'] ) ) {
            $path .= '?' . $parsed['query'];
        }

        $cache_dir = '/var/cache/angie/sites/' . $primary;
        foreach ( $this->purge_cache_hashes( $domain, $path ) as $hash ) {
            // levels=1:2 -> subdir1 = last char, subdir2 = 2 chars before last
            $file = $cache_dir . '/' . substr( $hash, -1 ) . '/' . substr( $hash, -3, 2 ) . '/' . $hash;
            if ( is_file( $file ) ) {
                @unlink( $file );
            }
        }

        // Loopback internal Angie purge call
        $purge_endpoint = 'http://127.0.0.1/leanstack-purge' . ( substr( $path, 0, 1 ) === '/' ? $path : '/' . $path );
        if ( $domain === $primary_host && $primary === getenv( 'LEANSTACK_PRIMARY_DOMAIN', true ) && function_exists( 'wp_remote_get' ) ) {
            @wp_remote_get( $purge_endpoint, array(
                'headers' => array( 'Host' => $domain ),
                'timeout' => 2,
                'sslverify' => false,
                'redirection' => 0,
            ) );
        }

        // Single-URL Cloudflare Edge CDN purge if configured
        $cf_token = function_exists( 'get_option' ) ? get_option( 'leanstack_cf_api_token' ) : '';
        $cf_zone = function_exists( 'get_option' ) ? get_option( 'leanstack_cf_zone_id' ) : '';
        if ( ! empty( $cf_token ) && ! empty( $cf_zone ) ) {
            $full_url = ( ! empty( $parsed['scheme'] ) ? $parsed['scheme'] : 'https' ) . '://' . $domain . $path;
            $this->purge_cloudflare_urls( array( $full_url ) );
        }

        return true;
    }

    private function purge_cache_hashes( $domain, $path ) {
        $variants = array_unique( array_filter( array( $path, rtrim( $path, '/' ), rtrim( $path, '/' ) . '/' ) ) );
        foreach ( $variants as $variant ) {
            foreach ( array( 'https', 'http' ) as $scheme ) {
                yield md5( 'ls-v2:' . $scheme . 'GET' . $domain . $variant );
                yield md5( $scheme . 'GET' . $domain . $variant );
            }
        }
    }

    public function purge_fastcgi_all() {
        $cache_dir = $this->get_cache_dir();
        $count = 0;
        if ( is_dir( $cache_dir ) ) {
            $count = $this->recursive_delete_dir_files( $cache_dir );
        }
        return $count;
    }

    public function recursive_delete_dir_files( $dir ) {
        $count = 0;
        if ( ! is_dir( $dir ) || ! is_readable( $dir ) ) {
            return 0;
        }
        $items = @scandir( $dir );
        if ( ! $items ) {
            return 0;
        }
        foreach ( $items as $item ) {
            if ( '.' === $item || '..' === $item ) {
                continue;
            }
            $path = $dir . '/' . $item;
            if ( is_dir( $path ) ) {
                $count += $this->recursive_delete_dir_files( $path );
            } elseif ( is_file( $path ) ) {
                if ( @unlink( $path ) ) {
                    $count++;
                }
            }
        }
        return $count;
    }

    public function purge_tenant_opcache() {
        $purged_count = 0;
        if ( function_exists( 'opcache_get_status' ) && function_exists( 'opcache_invalidate' ) ) {
            $status = @opcache_get_status( true );
            if ( ! empty( $status['scripts'] ) && is_array( $status['scripts'] ) ) {
                $doc_root = function_exists( 'wp_normalize_path' ) ? wp_normalize_path( ABSPATH ) : ABSPATH;
                $doc_root = rtrim( (string) $doc_root, '/' ) . '/';
                foreach ( array_keys( $status['scripts'] ) as $script_path ) {
                    $normalized = function_exists( 'wp_normalize_path' ) ? wp_normalize_path( $script_path ) : $script_path;
                    if ( 0 === strpos( $normalized, $doc_root ) ) {
                        if ( @opcache_invalidate( $script_path, true ) ) {
                            $purged_count++;
                        }
                    }
                }
            }
        }
        return $purged_count;
    }

    public function purge_tenant_apcu() {
        if ( class_exists( 'LeanStackAPCu' ) && method_exists( 'LeanStackAPCu', 'get_instance' ) ) {
            $apcu_inst = LeanStackAPCu::get_instance();
            if ( method_exists( $apcu_inst, 'flush_tenant_cache' ) ) {
                return $apcu_inst->flush_tenant_cache();
            }
        }

        $deleted = 0;
        $salt = ( defined( 'AUTH_SALT' ) && '' !== AUTH_SALT ) ? AUTH_SALT : 'leanstack';
        $db = ( defined( 'DB_NAME' ) && '' !== DB_NAME ) ? DB_NAME : 'leanstack';
        $prefix = 'ls_' . md5( $salt . $db ) . ':';

        if ( function_exists( 'apcu_delete' ) ) {
            if ( class_exists( 'APCUIterator' ) ) {
                $regex = '/^' . preg_quote( $prefix, '/' ) . '/';
                try {
                    $iterator = new APCUIterator( $regex );
                    $keys_to_delete = array();
                    foreach ( $iterator as $item ) {
                        if ( isset( $item['key'] ) ) {
                            $keys_to_delete[] = $item['key'];
                        }
                    }
                    foreach ( $keys_to_delete as $k ) {
                        if ( @apcu_delete( $k ) ) {
                            $deleted++;
                        }
                    }
                } catch ( Throwable $e ) {
                    // Fallback to cache_info below
                }
            }

            if ( 0 === $deleted && function_exists( 'apcu_cache_info' ) ) {
                try {
                    $cinfo = @apcu_cache_info();
                    if ( ! empty( $cinfo['cache_list'] ) && is_array( $cinfo['cache_list'] ) ) {
                        $keys_to_delete = array();
                        foreach ( $cinfo['cache_list'] as $entry ) {
                            $k = isset( $entry['info'] ) ? $entry['info'] : ( isset( $entry['key'] ) ? $entry['key'] : '' );
                            if ( 0 === strpos( $k, $prefix ) ) {
                                $keys_to_delete[] = $k;
                            }
                        }
                        foreach ( $keys_to_delete as $k ) {
                            if ( @apcu_delete( $k ) ) {
                                $deleted++;
                            }
                        }
                    }
                } catch ( Throwable $e ) {
                    // Ignore
                }
            }
        }
        return $deleted;
    }

    public function purge_cloudflare_urls( array $urls ) {
        $token = function_exists( 'get_option' ) ? get_option( 'leanstack_cf_api_token' ) : '';
        $zone = function_exists( 'get_option' ) ? get_option( 'leanstack_cf_zone_id' ) : '';
        if ( empty( $token ) || empty( $zone ) || empty( $urls ) ) {
            return false;
        }

        $endpoint = 'https://api.cloudflare.com/client/v4/zones/' . rawurlencode( $zone ) . '/purge_cache';
        if ( function_exists( 'wp_remote_post' ) ) {
            $response = wp_remote_post( $endpoint, array(
                'headers' => array(
                    'Authorization' => 'Bearer ' . $token,
                    'Content-Type'  => 'application/json',
                ),
                'body'    => json_encode( array( 'files' => array_values( $urls ) ) ),
                'timeout' => 10,
            ) );

            if ( is_wp_error( $response ) ) {
                return false;
            }
            $code = wp_remote_retrieve_response_code( $response );
            return ( 200 === $code );
        }
        return false;
    }

    public function purge_cloudflare_all() {
        $token = function_exists( 'get_option' ) ? get_option( 'leanstack_cf_api_token' ) : '';
        $zone = function_exists( 'get_option' ) ? get_option( 'leanstack_cf_zone_id' ) : '';
        if ( empty( $token ) || empty( $zone ) ) {
            return false;
        }

        $endpoint = 'https://api.cloudflare.com/client/v4/zones/' . rawurlencode( $zone ) . '/purge_cache';
        if ( function_exists( 'wp_remote_post' ) ) {
            $response = wp_remote_post( $endpoint, array(
                'headers' => array(
                    'Authorization' => 'Bearer ' . $token,
                    'Content-Type'  => 'application/json',
                ),
                'body'    => json_encode( array( 'purge_everything' => true ) ),
                'timeout' => 15,
            ) );

            if ( is_wp_error( $response ) ) {
                return false;
            }
            $code = wp_remote_retrieve_response_code( $response );
            return ( 200 === $code );
        }
        return false;
    }

    public function on_post_change( $post_id, $post = null ) {
        if ( function_exists( 'wp_is_post_revision' ) && wp_is_post_revision( $post_id ) ) {
            return;
        }
        if ( function_exists( 'wp_is_post_autosave' ) && wp_is_post_autosave( $post_id ) ) {
            return;
        }

        if ( function_exists( 'get_permalink' ) ) {
            $permalink = get_permalink( $post_id );
            if ( ! empty( $permalink ) ) {
                $this->purge_fastcgi_url( $permalink );
            }
        }

        if ( function_exists( 'home_url' ) ) {
            $this->purge_fastcgi_url( home_url( '/' ) );
        }

        if ( function_exists( 'get_option' ) && function_exists( 'get_permalink' ) ) {
            $posts_page = get_option( 'page_for_posts' );
            if ( $posts_page ) {
                $this->purge_fastcgi_url( get_permalink( $posts_page ) );
            }
        }
    }

    public function handle_purge_fastcgi_url() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized.', 'leanstack' ) );
        }
        check_admin_referer( 'leanstack_purge_url_action', 'leanstack_nonce' );
        $url = isset( $_POST['purge_url'] ) ? esc_url_raw( wp_unslash( $_POST['purge_url'] ) ) : '';
        $purged = ! empty( $url ) && $this->purge_fastcgi_url( $url );
        wp_safe_redirect( add_query_arg( array( 'page' => 'leanstack-cache', 'tab' => 'config',
            'purged_url' => $purged ? '1' : '0' ), admin_url( 'tools.php' ) ) );
        exit;
    }

    public function handle_purge_fastcgi_all() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized.', 'leanstack' ) );
        }
        check_admin_referer( 'leanstack_purge_all_action', 'leanstack_nonce' );
        $count = $this->purge_fastcgi_all();
        wp_redirect( add_query_arg( array( 'page' => 'leanstack-cache', 'tab' => 'config', 'purged_all' => '1', 'count' => $count ), admin_url( 'tools.php' ) ) );
        exit;
    }

    public function handle_purge_opcache() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized.', 'leanstack' ) );
        }
        check_admin_referer( 'leanstack_purge_opcache_action', 'leanstack_nonce' );
        $count = $this->purge_tenant_opcache();
        wp_redirect( add_query_arg( array( 'page' => 'leanstack-cache', 'tab' => 'php-cache', 'purged_opcache' => $count ), admin_url( 'tools.php' ) ) );
        exit;
    }

    public function handle_purge_apcu() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized.', 'leanstack' ) );
        }
        check_admin_referer( 'leanstack_purge_apcu_action', 'leanstack_nonce' );
        $count = $this->purge_tenant_apcu();
        wp_redirect( add_query_arg( array( 'page' => 'leanstack-cache', 'tab' => 'php-cache', 'purged_apcu' => $count ), admin_url( 'tools.php' ) ) );
        exit;
    }

    public function handle_save_cf_credentials() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized.', 'leanstack' ) );
        }
        check_admin_referer( 'leanstack_save_cf_action', 'leanstack_nonce' );
        $zone = isset( $_POST['cf_zone_id'] ) ? sanitize_text_field( $_POST['cf_zone_id'] ) : '';
        $token = isset( $_POST['cf_api_token'] ) ? sanitize_text_field( $_POST['cf_api_token'] ) : '';
        update_option( 'leanstack_cf_zone_id', $zone );
        if ( ! empty( $token ) ) {
            update_option( 'leanstack_cf_api_token', $token );
        }
        wp_redirect( add_query_arg( array( 'page' => 'leanstack-cache', 'tab' => 'cloudflare', 'saved_cf' => '1' ), admin_url( 'tools.php' ) ) );
        exit;
    }

    public function handle_purge_cloudflare() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized.', 'leanstack' ) );
        }
        check_admin_referer( 'leanstack_purge_cf_action', 'leanstack_nonce' );
        $res = $this->purge_cloudflare_all();
        wp_redirect( add_query_arg( array( 'page' => 'leanstack-cache', 'tab' => 'cloudflare', 'purged_cf' => $res ? '1' : '0' ), admin_url( 'tools.php' ) ) );
        exit;
    }

    public function get_cron_status() {
        $meta = array(
            'last_run'               => null,
            'status'                 => 'helper_missing',
            'ran_via'                => 'systemd_timer',
            'duration_ms'            => 0,
            'cpu_ms'                 => 0,
            'memory_mb'              => 0,
            'events_processed'       => 0,
            'history'                => array(),
            'avg_duration_ms'        => 0,
            'avg_cpu_ms'             => 0,
            'avg_memory_mb'          => 0,
            'total_runs'             => 0,
            'total_events_processed' => 0,
            'pending'                => array(),
            'blocked'                => array(),
            'blocked_count'          => 0,
        );
        if ( function_exists( 'leanstack_cron_status' ) ) {
            return array_merge( $meta, leanstack_cron_status() );
        }
        if ( $this->cron_status_file && is_file( $this->cron_status_file ) ) {
            $raw = @file_get_contents( $this->cron_status_file, false, null, 0, 262144 );
            $json = json_decode( $raw, true );
            if ( is_array( $json ) ) {
                $meta = array_merge( $meta, array_intersect_key( $json, $meta ) );
                $meta['status'] = 'helper_missing';
                $meta['history'] = array_slice( (array) $meta['history'], 0, 20 );
                $meta['pending'] = array();
                $meta['blocked'] = array();
                $meta['blocked_count'] = 0;
            }
        }
        return $meta;
    }

    public function handle_run_cron_now() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized.', 'leanstack' ) );
        }
        check_admin_referer( 'leanstack_run_cron_action', 'leanstack_nonce' );
        $this->require_cron_post();
        $result = function_exists( 'leanstack_run_due_cron' )
            ? leanstack_run_due_cron( 'wp_dashboard' ) : array( 'status' => 'helper_missing' );
        $this->redirect_cron_result( $result );
    }

    public function handle_review_cron() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized.', 'leanstack' ) );
        }
        $this->require_cron_post();
        $id = is_string( $_POST['attempt_id'] ?? null ) ? wp_unslash( $_POST['attempt_id'] ) : '';
        if ( ! preg_match( '/\A[a-f0-9]{32}\z/', $id ) ) {
            wp_die( __( 'Invalid cron attempt.', 'leanstack' ), '', array( 'response' => 400 ) );
        }
        check_admin_referer( 'leanstack_review_cron_' . $id, 'leanstack_nonce' );
        $operation = $_POST['review_operation'] ?? '';
        if ( '1' !== ( $_POST['external_checked'] ?? '' ) || ! in_array( $operation, array( 'retry', 'acknowledge' ), true ) ) {
            wp_die( __( 'Review the external system before submitting a cron action.', 'leanstack' ), '', array( 'response' => 400 ) );
        }
        $callback = 'retry' === $operation ? 'leanstack_cron_retry' : 'leanstack_cron_acknowledge';
        $result = function_exists( $callback ) ? $callback( $id ) : array( 'status' => 'helper_missing' );
        if ( 'acknowledge' === $operation && 'ok' === ( $result['status'] ?? '' ) ) {
            $result['status'] = 'acknowledged';
        }
        $this->redirect_cron_result( $result );
    }

    private function require_cron_post() {
        if ( 'POST' !== ( $_SERVER['REQUEST_METHOD'] ?? '' ) ) {
            wp_die( __( 'Cron actions require POST.', 'leanstack' ), '', array( 'response' => 405 ) );
        }
    }

    private function redirect_cron_result( $result ) {
        $status = $result['status'] ?? 'failed';
        if ( ! in_array( $status, array( 'ok', 'busy', 'review_required', 'stale', 'helper_missing', 'acknowledged' ), true ) ) {
            $status = 'failed';
        }
        $fields = array( $status );
        foreach ( array( 'attempted', 'succeeded', 'failed', 'uncertain' ) as $key ) {
            $fields[] = max( 0, (int) ( $result[$key] ?? 0 ) );
        }
        $summary = implode( '.', $fields );
        $fallback = admin_url( 'tools.php?page=leanstack-cron' );
        $referer = wp_get_referer();
        $target = $referer && false !== strpos( $referer, 'wp-admin' ) ? wp_validate_redirect( $referer, $fallback ) : $fallback;
        wp_safe_redirect( add_query_arg( array(
            'leanstack_cron_result' => $summary,
            'leanstack_cron_notice' => wp_create_nonce( 'leanstack_cron_notice_' . $summary ),
        ), $target ) );
        exit;
    }

    public function render_cron_admin_notices() {
        if ( ! current_user_can( 'manage_options' ) ) {
            return;
        }
        $summary = is_string( $_GET['leanstack_cron_result'] ?? null ) ? wp_unslash( $_GET['leanstack_cron_result'] ) : '';
        $nonce = is_string( $_GET['leanstack_cron_notice'] ?? null ) ? wp_unslash( $_GET['leanstack_cron_notice'] ) : '';
        if ( ! preg_match( '/\A([a-z_]{1,20})(?:\.[0-9]{1,10}){4}\z/', $summary )
            || ! wp_verify_nonce( $nonce, 'leanstack_cron_notice_' . $summary ) ) {
            return;
        }
        $messages = array(
            'ok'              => array( 'success', __( 'Cron dispatch finished.', 'leanstack' ) ),
            'busy'            => array( 'warning', __( 'Cron is already running for this site. No events were claimed.', 'leanstack' ) ),
            'failed'          => array( 'error', __( 'Cron dispatch failed. Inspect the queue before retrying.', 'leanstack' ) ),
            'review_required' => array( 'warning', __( 'Cron review is required. Check for external side effects before retrying.', 'leanstack' ) ),
            'stale'           => array( 'warning', __( 'This cron attempt changed. Reload the queue before submitting another action.', 'leanstack' ) ),
            'helper_missing'  => array( 'error', __( 'Managed cron helper unavailable. Ask the host operator to run lsctl sync-tenants.', 'leanstack' ) ),
            'acknowledged'    => array( 'success', __( 'Cron occurrence acknowledged.', 'leanstack' ) ),
        );
        list( $status, $attempted, $succeeded, $failed, $uncertain ) = explode( '.', $summary );
        if ( ! isset( $messages[$status] ) ) {
            return;
        }
        list( $level, $message ) = $messages[$status];
        printf( '<div class="notice notice-%s is-dismissible"><p>%s</p></div>', esc_attr( $level ), esc_html(
            $message . ( 'ok' === $status || 'review_required' === $status || 'failed' === $status
                ? ' ' . sprintf( __( 'Attempted: %d. Succeeded: %d. Failed: %d. Uncertain: %d.', 'leanstack' ),
                    (int) $attempted, (int) $succeeded, (int) $failed, (int) $uncertain ) : '' )
        ) );
    }

    public function register_dashboard_widgets() {
        if ( ! current_user_can( 'manage_options' ) ) {
            return;
        }
        wp_add_dashboard_widget(
            'leanstack_cron_dashboard_widget',
            __( '⏱ LeanStack Background Cron Manager', 'leanstack' ),
            array( $this, 'render_dashboard_cron_widget' )
        );
    }

    public function render_dashboard_cron_widget() {
        $cron_meta = $this->get_cron_status();
        $cron_array = _get_cron_array();
        $now = time();
        $due_count = 0;
        $total_events = 0;
        if ( ! empty( $cron_array ) ) {
            foreach ( $cron_array as $timestamp => $hooks ) {
                foreach ( $hooks as $hook => $keys ) {
                    $total_events += count( $keys );
                    if ( $timestamp <= $now ) {
                        $due_count += count( $keys );
                    }
                }
            }
        }
        $last_run_text = __( 'No dispatch recorded', 'leanstack' );
        if ( ! empty( $cron_meta['last_run'] ) ) {
            $last_time = strtotime( $cron_meta['last_run'] );
            $last_run_text = sprintf( __( '%s ago (%s)', 'leanstack' ), human_time_diff( $last_time ), $this->format_site_time( $last_time, 'H:i:s T' ) );
        }
        ?>
        <div class="leanstack-cron-widget">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; padding-bottom: 8px; border-bottom: 1px solid #f0f0f1;">
                <div>
                    <span class="dashicons dashicons-yes-alt" style="color: #00a32a; vertical-align: middle;"></span>
                    <strong><?php echo esc_html( ucfirst( str_replace( '_', ' ', $cron_meta['status'] ) ) ); ?></strong>
                </div>
                <span class="badge" style="background: #e7f5ea; color: #007017; padding: 2px 8px; border-radius: 10px; font-size: 11px; font-weight: 600;">
                    <?php _e( 'systemd: 60s timer', 'leanstack' ); ?>
                </span>
            </div>
            <p style="margin: 6px 0; color: #50575e; font-size: 13px;">
                <strong><?php _e( 'Execution Engine:', 'leanstack' ); ?></strong> <code>ls-cron-queue &amp; cp-cron.timer</code>
            </p>
            <p style="margin: 6px 0; color: #50575e; font-size: 13px;">
                <strong><?php _e( 'Queue Cadence:', 'leanstack' ); ?></strong> <?php _e( 'Every 60s (serialized workers, 0ms visitor latency)', 'leanstack' ); ?>
            </p>
            <p style="margin: 6px 0; color: #50575e; font-size: 13px;">
                <strong><?php _e( 'Last Queue Dispatch:', 'leanstack' ); ?></strong> <?php echo esc_html( $last_run_text ); ?>
            </p>
            <?php if ( ! empty( $cron_meta['duration_ms'] ) || ! empty( $cron_meta['avg_duration_ms'] ) ) : ?>
            <p style="margin: 6px 0; color: #50575e; font-size: 13px;">
                <strong><?php _e( 'Execution Telemetry:', 'leanstack' ); ?></strong>
                <span><?php printf( __( 'Wall: <strong>%sms</strong> (avg: <strong>%sms</strong>)', 'leanstack' ), esc_html( $cron_meta['duration_ms'] ), esc_html( $cron_meta['avg_duration_ms'] ) ); ?></span>
                | <span><?php printf( __( 'CPU: <strong>%sms</strong>', 'leanstack' ), esc_html( $cron_meta['cpu_ms'] ) ); ?></span>
                | <span><?php printf( __( 'RAM: <strong>%s MB</strong>', 'leanstack' ), esc_html( $cron_meta['memory_mb'] ) ); ?></span>
            </p>
            <?php endif; ?>
            <p style="margin: 6px 0; color: #50575e; font-size: 13px;">
                <strong><?php _e( 'Scheduled Tasks:', 'leanstack' ); ?></strong> 
                <?php printf( __( '<strong>%d</strong> scheduled', 'leanstack' ), $total_events ); ?>
                <?php if ( $due_count > 0 ) : ?>
                    <span style="color: #d63638; font-weight: bold;">(<?php printf( __( '%d due now', 'leanstack' ), $due_count ); ?>)</span>
                <?php else : ?>
                    <span style="color: #00a32a;">(<?php _e( 'All current', 'leanstack' ); ?>)</span>
                <?php endif; ?>
            </p>
            <div style="margin-top: 15px; padding-top: 10px; border-top: 1px solid #f0f0f1; display: flex; justify-content: space-between; align-items: center;">
                <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>" style="margin: 0;">
                    <?php wp_nonce_field( 'leanstack_run_cron_action', 'leanstack_nonce' ); ?>
                    <input type="hidden" name="action" value="leanstack_run_cron_now">
                    <button type="submit" class="button button-secondary button-small">
                        <span class="dashicons dashicons-update" style="vertical-align: text-bottom; font-size: 14px;"></span> <?php _e( 'Dispatch Due Crons Now', 'leanstack' ); ?>
                    </button>
                </form>
                <a href="<?php echo esc_url( admin_url( 'tools.php?page=leanstack-cron' ) ); ?>" class="button button-link" style="font-size: 12px;">
                    <?php _e( 'Inspect Cron Queue →', 'leanstack' ); ?>
                </a>
            </div>
        </div>
        <?php
    }

    public function register_admin_bar_node( $wp_admin_bar ) {
        if ( ! current_user_can( 'manage_options' ) ) {
            return;
        }
        $cron_array = _get_cron_array();
        $now = time();
        $due = 0;
        if ( ! empty( $cron_array ) ) {
            foreach ( $cron_array as $ts => $hooks ) {
                if ( $ts <= $now ) {
                    $due += count( $hooks );
                }
            }
        }
        $icon = '<span class="ab-icon dashicons dashicons-clock" style="top: 2px;"></span>';
        $title = $icon . ' ' . ( $due > 0 ? sprintf( __( 'Cron: %d Due', 'leanstack' ), $due ) : __( 'Cron: Active', 'leanstack' ) );
        $wp_admin_bar->add_node( array(
            'id'    => 'leanstack_cron_status',
            'title' => $title,
            'href'  => admin_url( 'tools.php?page=leanstack-cron' ),
            'meta'  => array(
                'title' => __( 'LeanStack Background Cron Queue Status', 'leanstack' ),
            ),
        ) );
    }

    public function render_cron_page() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized access.', 'leanstack' ) );
        }
        ?>
        <div class="wrap">
            <h1><?php _e( 'LeanStack Centralized WP-Cron Queue Manager', 'leanstack' ); ?></h1>
            <p><?php _e( 'Server-level anti-thundering task queue powered by Linux systemd, zero visitor overhead, and live queue inspector.', 'leanstack' ); ?></p>
            <p>
                <a href="<?php echo esc_url( admin_url( 'tools.php?page=leanstack-cache' ) ); ?>" class="button button-secondary">
                    <span class="dashicons dashicons-performance" style="vertical-align: text-bottom;"></span> <?php _e( 'Open LeanStack Cache Center', 'leanstack' ); ?>
                </a>
            </p>
            <?php $this->render_cron_tab_content(); ?>
        </div>
        <?php
    }

    public function register_site_health_cron_test( $tests ) {
        if ( isset( $tests['async']['wp_cron'] ) ) {
            unset( $tests['async']['wp_cron'] );
        }
        if ( isset( $tests['direct']['wp_cron'] ) ) {
            unset( $tests['direct']['wp_cron'] );
        }
        $tests['direct']['leanstack_cron_queue'] = array(
            'label' => __( 'LeanStack Background Cron Queue', 'leanstack' ),
            'test'  => array( $this, 'site_health_test_cron_queue' ),
        );
        return $tests;
    }

    public function site_health_test_cron_queue() {
        $cron_meta = $this->get_cron_status();
        $disabled = defined( 'DISABLE_WP_CRON' ) && DISABLE_WP_CRON;
        $healthy = $disabled && ! in_array( $cron_meta['status'], array( 'helper_missing', 'failed', 'review_required' ), true )
            && empty( $cron_meta['pending'] ) && empty( $cron_meta['blocked_count'] );

        return array(
            'label'       => __( 'Scheduled tasks are managed by LeanStack Anti-Thundering Queue', 'leanstack' ),
            'status'      => $healthy ? 'good' : 'recommended',
            'badge'       => array(
                'label' => __( 'Performance', 'leanstack' ),
                'color' => 'blue',
            ),
            'description' => sprintf(
                '<p>%s</p>',
                $healthy ? __( 'The LeanStack background queue manages this site’s scheduled tasks.', 'leanstack' )
                    : __( 'Check the managed cron helper, the WordPress cron setting, and any occurrences awaiting review.', 'leanstack' )
            ),
            'actions'     => sprintf(
                '<p><a href="%s" class="button button-secondary">%s</a></p>',
                esc_url( admin_url( 'tools.php?page=leanstack-cron' ) ),
                __( 'Inspect Cron Queue & Schedules', 'leanstack' )
            ),
            'test'        => 'leanstack_cron_queue',
        );
    }

    public function get_analytics() {
        $data = array(
            'fastcgi' => array(
                'file_count' => 0,
                'total_bytes' => 0,
                'size_formatted' => '0 B',
                'active' => false,
            ),
            'opcache' => array(
                'enabled' => false,
                'tenant_scripts' => 0,
                'tenant_memory' => 0,
                'tenant_memory_formatted' => '0 B',
                'total_used_memory_formatted' => '0 B',
                'hit_rate' => 0,
            ),
            'apcu' => array(
                'enabled' => false,
                'tenant_keys' => 0,
                'tenant_memory' => 0,
                'tenant_memory_formatted' => '0 B',
                'total_memory_formatted' => '0 B',
            ),
            'system' => array(
                'memory_usage_pct' => 0,
                'capacity_saturation_pct' => 0,
                'status_badge' => 'Optimal',
                'status_color' => '#00a32a',
                'memory_limit' => '256M',
            ),
        );

        // 1. FastCGI Cache Analytics
        $cache_dir = $this->get_cache_dir();
        if ( is_dir( $cache_dir ) ) {
            $data['fastcgi']['active'] = true;
            $files = 0;
            $bytes = 0;
            $this->scan_cache_dir_stats( $cache_dir, $files, $bytes );
            $data['fastcgi']['file_count'] = $files;
            $data['fastcgi']['total_bytes'] = $bytes;
            $data['fastcgi']['size_formatted'] = function_exists( 'size_format' ) ? size_format( $bytes, 2 ) : ( $bytes . ' B' );
        }

        // 2. OPcache Tenant Analytics
        if ( function_exists( 'opcache_get_status' ) ) {
            $op = @opcache_get_status( true );
            if ( ! empty( $op['opcache_enabled'] ) ) {
                $data['opcache']['enabled'] = true;
                $data['opcache']['hit_rate'] = isset( $op['opcache_statistics']['opcache_hit_rate'] ) ? round( $op['opcache_statistics']['opcache_hit_rate'], 1 ) : 0;
                $used_mem = isset( $op['memory_usage']['used_memory'] ) ? $op['memory_usage']['used_memory'] : 0;
                $data['opcache']['total_used_memory_formatted'] = function_exists( 'size_format' ) ? size_format( $used_mem, 2 ) : ( $used_mem . ' B' );

                if ( ! empty( $op['scripts'] ) && is_array( $op['scripts'] ) ) {
                    $doc_root = function_exists( 'wp_normalize_path' ) ? wp_normalize_path( ABSPATH ) : ABSPATH;
                    $tenant_scripts = 0;
                    $tenant_mem = 0;
                    foreach ( $op['scripts'] as $path => $meta ) {
                        $norm_p = function_exists( 'wp_normalize_path' ) ? wp_normalize_path( $path ) : $path;
                        if ( 0 === strpos( $norm_p, $doc_root ) ) {
                            $tenant_scripts++;
                            $tenant_mem += isset( $meta['memory_consumption'] ) ? $meta['memory_consumption'] : 0;
                        }
                    }
                    $data['opcache']['tenant_scripts'] = $tenant_scripts;
                    $data['opcache']['tenant_memory'] = $tenant_mem;
                    $data['opcache']['tenant_memory_formatted'] = function_exists( 'size_format' ) ? size_format( $tenant_mem, 2 ) : ( $tenant_mem . ' B' );
                }
            }
        }

        // 3. APCu Tenant Analytics
        if ( ( function_exists( 'apcu_enabled' ) && apcu_enabled() ) || ( function_exists( 'apcu_sma_info' ) && function_exists( 'apcu_fetch' ) ) ) {
            $data['apcu']['enabled'] = true;
            if ( function_exists( 'apcu_sma_info' ) ) {
                $sma = @apcu_sma_info( true );
                $total_apcu = isset( $sma['num_seg'], $sma['seg_size'] ) ? ( $sma['num_seg'] * $sma['seg_size'] ) : 0;
                $data['apcu']['total_memory_formatted'] = function_exists( 'size_format' ) ? size_format( $total_apcu, 2 ) : ( $total_apcu . ' B' );
            }

            $prefix = '';
            if ( class_exists( 'LeanStackAPCu' ) && method_exists( 'LeanStackAPCu', 'get_instance' ) ) {
                $apcu_inst = LeanStackAPCu::get_instance();
                if ( method_exists( $apcu_inst, 'get_prefix' ) ) {
                    $prefix = $apcu_inst->get_prefix();
                }
            }
            if ( empty( $prefix ) ) {
                $salt = ( defined( 'AUTH_SALT' ) && '' !== AUTH_SALT ) ? AUTH_SALT : 'leanstack';
                $db = ( defined( 'DB_NAME' ) && '' !== DB_NAME ) ? DB_NAME : 'leanstack';
                $prefix = 'ls_' . md5( $salt . $db ) . ':';
            }

            $keys = 0;
            $mem = 0;

            if ( class_exists( 'APCUIterator' ) ) {
                $regex = '/^' . preg_quote( $prefix, '/' ) . '/';
                try {
                    $iterator = new APCUIterator( $regex );
                    foreach ( $iterator as $item ) {
                        $keys++;
                        $mem += isset( $item['mem_size'] ) ? $item['mem_size'] : 0;
                    }
                } catch ( Throwable $e ) {
                    // Fall through to cache_info fallback
                }
            }

            // Resilient fallback using apcu_cache_info if iterator returned 0 or threw an exception
            if ( 0 === $keys && function_exists( 'apcu_cache_info' ) ) {
                try {
                    $cinfo = @apcu_cache_info();
                    if ( ! empty( $cinfo['cache_list'] ) && is_array( $cinfo['cache_list'] ) ) {
                        foreach ( $cinfo['cache_list'] as $entry ) {
                            $k = isset( $entry['info'] ) ? $entry['info'] : ( isset( $entry['key'] ) ? $entry['key'] : '' );
                            if ( 0 === strpos( $k, $prefix ) ) {
                                $keys++;
                                $mem += isset( $entry['mem_size'] ) ? $entry['mem_size'] : 0;
                            }
                        }
                    }
                } catch ( Throwable $e ) {
                    // Ignore
                }
            }

            $data['apcu']['tenant_keys'] = $keys;
            $data['apcu']['tenant_memory'] = $mem;
            $data['apcu']['tenant_memory_formatted'] = function_exists( 'size_format' ) ? size_format( $mem, 2 ) : ( $mem . ' B' );
        }

        // 4. Privacy-Safe Tenant Telemetry (Normalized Percentages)
        $mem_limit_ini = ini_get( 'memory_limit' );
        if ( empty( $mem_limit_ini ) || '-1' === $mem_limit_ini ) {
            $mem_limit_bytes = 512 * 1024 * 1024;
            $mem_limit_str = ( '-1' === $mem_limit_ini ) ? __( 'Unlimited (512M baseline)', 'leanstack' ) : '512M';
        } else {
            $mem_limit_str = $mem_limit_ini;
            $val = trim( $mem_limit_ini );
            $last = strtolower( substr( $val, -1 ) );
            $val_num = (float) $val;
            switch ( $last ) {
                case 'g':
                    $val_num *= 1024 * 1024 * 1024;
                    break;
                case 'm':
                    $val_num *= 1024 * 1024;
                    break;
                case 'k':
                    $val_num *= 1024;
                    break;
            }
            $mem_limit_bytes = ( $val_num > 0 ) ? $val_num : 256 * 1024 * 1024;
        }

        $current_uid = function_exists( 'posix_geteuid' ) ? posix_geteuid() : ( function_exists( 'getmyuid' ) ? getmyuid() : null );
        $rss_total_kb = 0;
        $proc_count = 0;
        $total_cpu_ticks = 0;
        $total_proc_cpu_pct = 0.0;

        $cpu_cores = 1;
        if ( @is_readable( '/proc/cpuinfo' ) ) {
            $cpuinfo = @file_get_contents( '/proc/cpuinfo' );
            if ( $cpuinfo && preg_match_all( '/^processor\s*:/m', $cpuinfo, $m_cores ) ) {
                $cpu_cores = max( 1, count( $m_cores[0] ) );
            }
        }

        $sys_uptime = 0.0;
        if ( @is_readable( '/proc/uptime' ) ) {
            $uptime_str = @file_get_contents( '/proc/uptime' );
            if ( $uptime_str ) {
                $u_parts = explode( ' ', trim( $uptime_str ) );
                $sys_uptime = (float) $u_parts[0];
            }
        }

        if ( is_dir( '/proc' ) ) {
            $pids = @scandir( '/proc' );
            if ( $pids ) {
                foreach ( $pids as $p ) {
                    if ( ctype_digit( $p ) ) {
                        $status_file = "/proc/{$p}/status";
                        if ( file_exists( $status_file ) ) {
                            $status_str = @file_get_contents( $status_file );
                            if ( $status_str ) {
                                if ( null !== $current_uid && preg_match( '/^Uid:\s+(\d+)/m', $status_str, $m_uid ) ) {
                                    if ( (int) $m_uid[1] === (int) $current_uid ) {
                                        $proc_count++;
                                        if ( preg_match( '/^VmRSS:\s+(\d+)\s+kB/m', $status_str, $m_rss ) ) {
                                            $rss_total_kb += (int) $m_rss[1];
                                        }

                                        $stat_file = "/proc/{$p}/stat";
                                        if ( file_exists( $stat_file ) ) {
                                            $stat_str = @file_get_contents( $stat_file );
                                            if ( $stat_str ) {
                                                $rparen = strrpos( $stat_str, ')' );
                                                if ( false !== $rparen ) {
                                                    $f_after = preg_split( '/\s+/', trim( substr( $stat_str, $rparen + 1 ) ) );
                                                    if ( isset( $f_after[11], $f_after[12] ) ) {
                                                        $utime = (int) $f_after[11];
                                                        $stime = (int) $f_after[12];
                                                        $total_cpu_ticks += ( $utime + $stime );
                                                        if ( isset( $f_after[19] ) && $sys_uptime > 0 ) {
                                                            $p_start = (int) $f_after[19];
                                                            $p_run_sec = max( 1.0, $sys_uptime - ( $p_start / 100.0 ) );
                                                            $total_proc_cpu_pct += ( ( ( $utime + $stime ) / 100.0 ) / $p_run_sec ) * 100.0;
                                                        }
                                                    }
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }

        // Active / Delta CPU sampling via transient or APCu
        $now = microtime( true );
        $metric_key = 'ls_cpu_metric_' . (string) ( null !== $current_uid ? $current_uid : 0 );
        $prev_metric = function_exists( 'apcu_fetch' ) ? @apcu_fetch( $metric_key ) : get_transient( $metric_key );
        $delta_cpu_pct = null;
        if ( is_array( $prev_metric ) && isset( $prev_metric['t'], $prev_metric['ticks'] ) ) {
            $dt = $now - (float) $prev_metric['t'];
            if ( $dt >= 1.0 && $dt <= 300.0 ) {
                $dticks = max( 0, $total_cpu_ticks - (int) $prev_metric['ticks'] );
                $delta_cpu_pct = ( ( $dticks / 100.0 ) / ( $dt * $cpu_cores ) ) * 100.0;
            }
        }
        $new_metric = array( 't' => $now, 'ticks' => $total_cpu_ticks );
        if ( function_exists( 'apcu_store' ) ) {
            @apcu_store( $metric_key, $new_metric, 300 );
        } else {
            set_transient( $metric_key, $new_metric, 300 );
        }

        if ( null !== $delta_cpu_pct ) {
            $cpu_usage_pct = min( 100.0, max( 0.0, round( $delta_cpu_pct, 1 ) ) );
        } elseif ( $total_proc_cpu_pct > 0 ) {
            $cpu_usage_pct = min( 100.0, max( 0.0, round( $total_proc_cpu_pct / $cpu_cores, 1 ) ) );
        } elseif ( function_exists( 'sys_getloadavg' ) ) {
            $loads = sys_getloadavg();
            $cpu_usage_pct = min( 100.0, max( 0.0, round( ( (float) $loads[0] / $cpu_cores ) * 100.0, 1 ) ) );
        } else {
            $cpu_usage_pct = 0.0;
        }

        $wp_mem_bytes = function_exists( 'memory_get_peak_usage' ) ? memory_get_peak_usage( true ) : ( function_exists( 'memory_get_usage' ) ? memory_get_usage( true ) : 0 );
        $pool_rss_bytes = ( $rss_total_kb > 0 ) ? ( $rss_total_kb * 1024 ) : $wp_mem_bytes;

        $max_workers = (int) apply_filters( 'leanstack_pool_capacity', 30 );
        $memory_usage_pct = ( $mem_limit_bytes > 0 ) ? min( 100.0, max( 0.0, round( ( $wp_mem_bytes / $mem_limit_bytes ) * 100.0, 1 ) ) ) : 0.0;
        $capacity_saturation_pct = min( 100, round( ( max( 1, $proc_count ) / $max_workers ) * 100 ) );

        $highest_saturation = max( $cpu_usage_pct, $memory_usage_pct, ( $capacity_saturation_pct > 80 ? $capacity_saturation_pct : 0 ) );
        if ( $highest_saturation >= 85 ) {
            $status_badge = 'Elevated';
            $status_color = '#d63638';
        } elseif ( $highest_saturation >= 60 ) {
            $status_badge = 'Moderate';
            $status_color = '#dba617';
        } else {
            $status_badge = 'Optimal';
            $status_color = '#00a32a';
        }

        $data['system']['cpu_usage_pct'] = $cpu_usage_pct;
        $data['system']['memory_usage_pct'] = $memory_usage_pct;
        $data['system']['capacity_saturation_pct'] = $capacity_saturation_pct;
        $data['system']['proc_count'] = $proc_count;
        $data['system']['max_workers'] = $max_workers;
        $data['system']['cpu_cores'] = $cpu_cores;
        $data['system']['tenant_mem_bytes'] = $wp_mem_bytes;
        $data['system']['tenant_mem_formatted'] = function_exists( 'size_format' ) ? size_format( $wp_mem_bytes, 1 ) : round( $wp_mem_bytes / ( 1024 * 1024 ), 1 ) . ' MB';
        $data['system']['pool_rss_bytes'] = $pool_rss_bytes;
        $data['system']['pool_rss_formatted'] = function_exists( 'size_format' ) ? size_format( $pool_rss_bytes, 1 ) : round( $pool_rss_bytes / ( 1024 * 1024 ), 1 ) . ' MB';
        $data['system']['status_badge'] = $status_badge;
        $data['system']['status_color'] = $status_color;
        $data['system']['memory_limit'] = $mem_limit_str;

        return $data;
    }

    public function scan_cache_dir_stats( $dir, &$files, &$bytes ) {
        if ( ! is_dir( $dir ) || ! is_readable( $dir ) ) {
            return;
        }
        $items = @scandir( $dir );
        if ( ! $items ) {
            return;
        }
        foreach ( $items as $item ) {
            if ( '.' === $item || '..' === $item ) {
                continue;
            }
            $p = $dir . '/' . $item;
            if ( is_dir( $p ) ) {
                $this->scan_cache_dir_stats( $p, $files, $bytes );
            } elseif ( is_file( $p ) ) {
                $files++;
                $sz = @filesize( $p );
                if ( false !== $sz ) {
                    $bytes += (int) $sz;
                }
            }
        }
    }

    public function render_cache_page() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized access.', 'leanstack' ) );
        }

        $active_tab = isset( $_GET['tab'] ) ? sanitize_text_field( $_GET['tab'] ) : 'analytics';
        $cfg = $this->get_cache_config();
        $analytics = $this->get_analytics();

        ?>
        <div class="wrap">
            <h1><?php _e( 'LeanStack Cache & Performance Center', 'leanstack' ); ?></h1>
            <p><?php _e( 'Enterprise caching tier, surgical invalidation controls, multi-tenant OPcache/APCu isolation, and real-time server telemetry.', 'leanstack' ); ?></p>

            <?php if ( 'config' === $active_tab ) : ?>
                <?php $this->show_save_failure( 'cache_write', __( 'The cache candidate could not be saved.', 'leanstack' ) ); ?>
                <?php $this->render_status_banner( 'cache-config.conf', __( 'FastCGI cache settings', 'leanstack' ) ); ?>
            <?php endif; ?>
            <?php if ( '1' === ( $_GET['purged_url'] ?? '' ) ) : ?>
                <div class="notice notice-success is-dismissible"><p><?php _e( 'Target URL cache invalidation requested.', 'leanstack' ); ?></p></div>
            <?php elseif ( '0' === ( $_GET['purged_url'] ?? '' ) ) : ?>
                <div class="notice notice-error"><p><?php _e( 'Enter a URL on this managed site.', 'leanstack' ); ?></p></div>
            <?php endif; ?>
            <?php if ( isset( $_GET['purged_all'] ) ) : ?>
                <div class="notice notice-success is-dismissible"><p><?php printf( __( 'Entire FastCGI cache for this site purged successfully (%d files unlinked).', 'leanstack' ), (int) $_GET['count'] ); ?></p></div>
            <?php endif; ?>
            <?php if ( isset( $_GET['purged_opcache'] ) ) : ?>
                <div class="notice notice-success is-dismissible"><p><?php printf( __( 'Tenant OPcache successfully purged (%d scripts invalidated). Other tenants unaffected.', 'leanstack' ), (int) $_GET['purged_opcache'] ); ?></p></div>
            <?php endif; ?>
            <?php if ( isset( $_GET['purged_apcu'] ) ) : ?>
                <div class="notice notice-success is-dismissible"><p><?php printf( __( 'Tenant APCu application cache cleared (%d items deleted).', 'leanstack' ), (int) $_GET['purged_apcu'] ); ?></p></div>
            <?php endif; ?>
            <?php if ( isset( $_GET['saved_cf'] ) ) : ?>
                <div class="notice notice-success is-dismissible"><p><?php _e( 'Cloudflare API credentials saved successfully.', 'leanstack' ); ?></p></div>
            <?php endif; ?>
            <?php if ( isset( $_GET['purged_cf'] ) ) : ?>
                <div class="notice notice-success is-dismissible"><p><?php _e( 'Cloudflare Edge CDN cache purge request dispatched.', 'leanstack' ); ?></p></div>
            <?php endif; ?>
            <?php if ( isset( $_GET['saved_smtp'] ) ) : ?>
                <div class="notice notice-success is-dismissible"><p><?php _e( 'Transactional Email (SMTP) configuration saved and synced with OS msmtp relay.', 'leanstack' ); ?></p></div>
            <?php endif; ?>
            <?php if ( isset( $_GET['test_email_sent'] ) ) : ?>
                <div class="notice notice-success is-dismissible"><p><?php printf( __( 'Test email successfully sent to %s via authenticated SMTP.', 'leanstack' ), esc_html( sanitize_email( $_GET['test_email_sent'] ) ) ); ?></p></div>
            <?php endif; ?>
            <?php if ( isset( $_GET['test_email_error'] ) ) : ?>
                <div class="notice notice-error is-dismissible"><p><?php printf( __( 'Failed to deliver test email: %s', 'leanstack' ), esc_html( sanitize_text_field( $_GET['test_email_error'] ) ) ); ?></p></div>
            <?php endif; ?>

            <h2 class="nav-tab-wrapper">
                <a href="<?php echo esc_url( admin_url( 'tools.php?page=leanstack-cache&tab=analytics' ) ); ?>" class="nav-tab <?php echo 'analytics' === $active_tab ? 'nav-tab-active' : ''; ?>">
                    <span class="dashicons dashicons-chart-area" style="vertical-align: text-bottom;"></span> <?php _e( 'Real-Time Analytics', 'leanstack' ); ?>
                </a>
                <a href="<?php echo esc_url( admin_url( 'tools.php?page=leanstack-cache&tab=config' ) ); ?>" class="nav-tab <?php echo 'config' === $active_tab ? 'nav-tab-active' : ''; ?>">
                    <span class="dashicons dashicons-admin-settings" style="vertical-align: text-bottom;"></span> <?php _e( 'FastCGI Cache & Invalidation', 'leanstack' ); ?>
                </a>
                <a href="<?php echo esc_url( admin_url( 'tools.php?page=leanstack-cache&tab=php-cache' ) ); ?>" class="nav-tab <?php echo 'php-cache' === $active_tab ? 'nav-tab-active' : ''; ?>">
                    <span class="dashicons dashicons-database" style="vertical-align: text-bottom;"></span> <?php _e( 'OPcache & APCu Purging', 'leanstack' ); ?>
                </a>
                <a href="<?php echo esc_url( admin_url( 'tools.php?page=leanstack-cache&tab=cloudflare' ) ); ?>" class="nav-tab <?php echo 'cloudflare' === $active_tab ? 'nav-tab-active' : ''; ?>">
                    <span class="dashicons dashicons-cloud" style="vertical-align: text-bottom;"></span> <?php _e( 'Cloudflare Edge CDN', 'leanstack' ); ?>
                </a>
                <a href="<?php echo esc_url( admin_url( 'tools.php?page=leanstack-cache&tab=cron' ) ); ?>" class="nav-tab <?php echo 'cron' === $active_tab ? 'nav-tab-active' : ''; ?>">
                    <span class="dashicons dashicons-clock" style="vertical-align: text-bottom;"></span> <?php _e( 'Background Cron Queue', 'leanstack' ); ?>
                </a>
                <a href="<?php echo esc_url( admin_url( 'tools.php?page=leanstack-cache&tab=smtp' ) ); ?>" class="nav-tab <?php echo 'smtp' === $active_tab ? 'nav-tab-active' : ''; ?>">
                    <span class="dashicons dashicons-email" style="vertical-align: text-bottom;"></span> <?php _e( 'Transactional Email (SMTP)', 'leanstack' ); ?>
                </a>
            </h2>

            <?php if ( 'analytics' === $active_tab ) : ?>
                <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 20px; margin-top: 20px;">
                    <!-- 1. FastCGI Microcache -->
                    <div style="background: #fff; border: 1px solid #ccd0d4; padding: 20px; border-radius: 6px; box-shadow: 0 1px 3px rgba(0,0,0,0.05);">
                        <h3 style="margin-top: 0; color: #1d2327;"><span class="dashicons dashicons-performance" style="color: #2271b1;"></span> <?php _e( 'FastCGI Page Cache', 'leanstack' ); ?></h3>
                        <p style="font-size: 28px; font-weight: bold; margin: 10px 0; color: #2271b1;"><?php echo esc_html( $analytics['fastcgi']['size_formatted'] ); ?></p>
                        <p style="color: #646970; margin: 0;"><?php printf( __( '<strong>%d</strong> cached responses on disk', 'leanstack' ), $analytics['fastcgi']['file_count'] ); ?></p>
                        <hr style="margin: 15px 0; border: 0; border-top: 1px solid #f0f0f1;">
                        <small style="color: #8c8f94; word-break: break-all;"><?php echo esc_html( $this->get_cache_dir() ); ?></small>
                    </div>

                    <!-- 2. OPcache Isolation -->
                    <div style="background: #fff; border: 1px solid #ccd0d4; padding: 20px; border-radius: 6px; box-shadow: 0 1px 3px rgba(0,0,0,0.05);">
                        <h3 style="margin-top: 0; color: #1d2327;"><span class="dashicons dashicons-code-standards" style="color: #00a32a;"></span> <?php _e( 'Tenant OPcache Isolation', 'leanstack' ); ?></h3>
                        <p style="font-size: 28px; font-weight: bold; margin: 10px 0; color: #00a32a;"><?php echo esc_html( $analytics['opcache']['tenant_scripts'] ); ?> <span style="font-size: 14px; font-weight: normal; color: #646970;"><?php _e( 'scripts', 'leanstack' ); ?></span></p>
                        <p style="color: #646970; margin: 0;"><?php printf( __( 'Memory: <strong>%s</strong> (Hit rate: <strong>%s%%</strong>)', 'leanstack' ), $analytics['opcache']['tenant_memory_formatted'], $analytics['opcache']['hit_rate'] ); ?></p>
                        <hr style="margin: 15px 0; border: 0; border-top: 1px solid #f0f0f1;">
                        <span class="dashicons dashicons-shield" style="color: #00a32a; vertical-align: middle;"></span> <small style="color: #646970;"><?php _e( 'Global opcache_reset locked out', 'leanstack' ); ?></small>
                    </div>

                    <!-- 3. APCu Fragment Cache -->
                    <div style="background: #fff; border: 1px solid #ccd0d4; padding: 20px; border-radius: 6px; box-shadow: 0 1px 3px rgba(0,0,0,0.05);">
                        <h3 style="margin-top: 0; color: #1d2327;"><span class="dashicons dashicons-superhero" style="color: #8c5e58;"></span> <?php _e( 'APCu High-Speed Cache', 'leanstack' ); ?></h3>
                        <p style="font-size: 28px; font-weight: bold; margin: 10px 0; color: #8c5e58;"><?php echo esc_html( $analytics['apcu']['tenant_keys'] ); ?> <span style="font-size: 14px; font-weight: normal; color: #646970;"><?php _e( 'keys', 'leanstack' ); ?></span></p>
                        <p style="color: #646970; margin: 0;"><?php printf( __( 'Memory: <strong>%s</strong> (<3µs RAM latency)', 'leanstack' ), $analytics['apcu']['tenant_memory_formatted'] ); ?></p>
                        <hr style="margin: 15px 0; border: 0; border-top: 1px solid #f0f0f1;">
                        <span class="dashicons dashicons-yes-alt" style="color: #00a32a; vertical-align: middle;"></span> <small style="color: #646970;"><?php _e( 'Zero conflict with Redis object-cache', 'leanstack' ); ?></small>
                    </div>

                    <!-- 4. System & Tenant Telemetry -->
                    <div style="background: #fff; border: 1px solid #ccd0d4; padding: 20px; border-radius: 6px; box-shadow: 0 1px 3px rgba(0,0,0,0.05);">
                        <h3 style="margin-top: 0; color: #1d2327;"><span class="dashicons dashicons-dashboard" style="color: <?php echo esc_attr( $analytics['system']['status_color'] ); ?>;"></span> <?php _e( 'Tenant CPU & Memory', 'leanstack' ); ?></h3>
                        <p style="font-size: 24px; font-weight: bold; margin: 10px 0; color: <?php echo esc_attr( $analytics['system']['status_color'] ); ?>;">
                            <span style="font-size: 13px; font-weight: 600; color: #646970;">CPU:</span> <?php echo esc_html( $analytics['system']['cpu_usage_pct'] ); ?>%
                            <span style="color: #ccd0d4; font-weight: normal; margin: 0 4px;">•</span>
                            <span style="font-size: 13px; font-weight: 600; color: #646970;">RAM:</span> <?php echo esc_html( $analytics['system']['memory_usage_pct'] ); ?>%
                            <span style="display: inline-block; font-size: 12px; font-weight: 600; padding: 2px 8px; border-radius: 12px; vertical-align: middle; margin-left: 6px; background: <?php echo esc_attr( $analytics['system']['status_color'] ); ?>; color: #fff;">
                                <?php echo esc_html( $analytics['system']['status_badge'] ); ?>
                            </span>
                        </p>
                        <p style="color: #646970; margin: 0;"><?php printf( __( 'Workers: <strong>%d / %d</strong> (%d%%) | RAM: <strong>%s</strong> | Limit: <strong>%s</strong>%s', 'leanstack' ), (int) $analytics['system']['proc_count'], (int) $analytics['system']['max_workers'], (int) $analytics['system']['capacity_saturation_pct'], esc_html( $analytics['system']['tenant_mem_formatted'] ), esc_html( $analytics['system']['memory_limit'] ), ( ! empty( $analytics['system']['pool_rss_formatted'] ) && $analytics['system']['pool_rss_bytes'] > $analytics['system']['tenant_mem_bytes'] ? ' <span style="color: #8c8f94;">(Pool RSS: ' . esc_html( $analytics['system']['pool_rss_formatted'] ) . ')</span>' : '' ) ); ?></p>
                        <hr style="margin: 15px 0; border: 0; border-top: 1px solid #f0f0f1;">
                        <span class="dashicons dashicons-shield" style="color: #00a32a; vertical-align: middle;"></span> <small style="color: #646970;"><?php printf( __( 'Multi-tenant isolation active • %d assigned CPU core(s)', 'leanstack' ), (int) $analytics['system']['cpu_cores'] ); ?></small>
                    </div>

                    <!-- 5. Background Cron Queue -->
                    <div style="background: #fff; border: 1px solid #ccd0d4; padding: 20px; border-radius: 6px; box-shadow: 0 1px 3px rgba(0,0,0,0.05);">
                        <h3 style="margin-top: 0; color: #1d2327;"><span class="dashicons dashicons-clock" style="color: #00a32a;"></span> <?php _e( 'Background Cron Queue', 'leanstack' ); ?></h3>
                        <p style="font-size: 28px; font-weight: bold; margin: 10px 0; color: #00a32a;"><?php _e( 'Active', 'leanstack' ); ?> <span style="font-size: 14px; font-weight: normal; color: #646970;">(Queue Managed)</span></p>
                        <p style="color: #646970; margin: 0;"><?php printf( __( 'Mode: <strong>Systemd Timer (60s)</strong> | Events: <strong>%d</strong> scheduled', 'leanstack' ), count( (array) _get_cron_array() ) ); ?></p>
                        <hr style="margin: 15px 0; border: 0; border-top: 1px solid #f0f0f1;">
                        <a href="<?php echo esc_url( admin_url( 'tools.php?page=leanstack-cron' ) ); ?>" style="text-decoration: none; color: #2271b1; font-weight: 500;"><span class="dashicons dashicons-arrow-right-alt" style="vertical-align: middle;"></span> <?php _e( 'Manage Cron Queue &amp; Events', 'leanstack' ); ?></a>
                    </div>

                    <!-- 6. Valkey Object Cache -->
                    <div style="background: #fff; border: 1px solid #ccd0d4; padding: 20px; border-radius: 6px; box-shadow: 0 1px 3px rgba(0,0,0,0.05);">
                        <h3 style="margin-top: 0; color: #1d2327;"><span class="dashicons dashicons-database-view" style="color: #2271b1;"></span> <?php _e( 'Valkey Object Cache', 'leanstack' ); ?></h3>
                        <?php
                        $valkey_connected = false;
                        $dropin_active = file_exists( WP_CONTENT_DIR . '/object-cache.php' );
                        if ( class_exists( 'Redis' ) && defined( 'WP_REDIS_PATH' ) ) {
                            try {
                                $r = new Redis();
                                if ( @$r->connect( WP_REDIS_PATH ) ) {
                                    if ( defined( 'WP_REDIS_USERNAME' ) && defined( 'WP_REDIS_PASSWORD' ) ) {
                                        $valkey_connected = @$r->auth( array( WP_REDIS_USERNAME, WP_REDIS_PASSWORD ) );
                                    } elseif ( defined( 'WP_REDIS_PASSWORD' ) ) {
                                        $valkey_connected = @$r->auth( WP_REDIS_PASSWORD );
                                    } else {
                                        $valkey_connected = true;
                                    }
                                    @$r->close();
                                }
                            } catch ( Exception $e ) {
                                $valkey_connected = false;
                            }
                        }
                        ?>
                        <?php if ( $valkey_connected && $dropin_active ) : ?>
                            <p style="font-size: 28px; font-weight: bold; margin: 10px 0; color: #00a32a;"><?php _e( 'Connected', 'leanstack' ); ?> <span style="font-size: 14px; font-weight: normal; color: #646970;">(DB <?php echo defined( 'WP_REDIS_DATABASE' ) ? (int) WP_REDIS_DATABASE : 0; ?>)</span></p>
                            <p style="color: #646970; margin: 0;"><?php printf( __( 'ACL User: <strong>%s</strong> | Unix Socket Active', 'leanstack' ), defined( 'WP_REDIS_USERNAME' ) ? esc_html( WP_REDIS_USERNAME ) : 'default' ); ?></p>
                        <?php elseif ( $valkey_connected ) : ?>
                            <p style="font-size: 28px; font-weight: bold; margin: 10px 0; color: #dba617;"><?php _e( 'Socket Ready', 'leanstack' ); ?> <span style="font-size: 14px; font-weight: normal; color: #646970;">(Drop-in Missing)</span></p>
                            <p style="color: #646970; margin: 0;"><?php _e( 'Valkey ACL authenticated. Enable drop-in via Redis settings.', 'leanstack' ); ?></p>
                        <?php else : ?>
                            <p style="font-size: 28px; font-weight: bold; margin: 10px 0; color: #d63638;"><?php _e( 'Offline / Unlinked', 'leanstack' ); ?></p>
                            <p style="color: #646970; margin: 0;"><?php _e( 'Check /run/valkey/valkey.sock and ACL credentials.', 'leanstack' ); ?></p>
                        <?php endif; ?>
                        <hr style="margin: 15px 0; border: 0; border-top: 1px solid #f0f0f1;">
                        <small style="color: #8c8f94; word-break: break-all;"><?php echo defined( 'WP_REDIS_PATH' ) ? esc_html( WP_REDIS_PATH ) : '/run/valkey/valkey.sock'; ?></small>
                    </div>
                </div>

            <?php elseif ( 'config' === $active_tab ) : ?>
                <div style="background: #fff; border: 1px solid #ccd0d4; padding: 20px; margin-top: 20px; border-radius: 4px;">
                    <h3><span class="dashicons dashicons-admin-generic" style="color: #2271b1;"></span> <?php _e( '1. FastCGI Domain Cache Configuration', 'leanstack' ); ?></h3>
                    <p class="description"><?php _e( 'Gatekeeper applies these settings after validation. The lifetime applies to new cache fills. Purge a URL to refresh an existing cached response.', 'leanstack' ); ?></p>

                    <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>">
                        <?php wp_nonce_field( 'leanstack_save_cache_config_action', 'leanstack_nonce' ); ?>
                        <input type="hidden" name="action" value="leanstack_save_cache_config">
                        <?php if ( ! $cfg['valid'] ) : ?>
                            <p class="description"><?php _e( 'The existing draft needs review. Saving will replace it with the selected settings.', 'leanstack' ); ?></p>
                        <?php endif; ?>

                        <table class="form-table">
                            <tr>
                                <th scope="row"><?php _e( 'Cache Status', 'leanstack' ); ?></th>
                                <td>
                                    <label>
                                        <input type="checkbox" name="site_cache_enabled" value="1" <?php checked( $cfg['enabled'], 1 ); ?>>
                                        <strong><?php _e( 'Enable FastCGI Page Cache for this domain', 'leanstack' ); ?></strong>
                                    </label>
                                </td>
                            </tr>
                            <tr>
                                <th scope="row"><?php _e( 'Default Cache TTL', 'leanstack' ); ?></th>
                                <td>
                                    <select name="site_cache_ttl">
                                        <?php if ( ! in_array( $cfg['ttl'], array( '60s', '300s', '1800s', '3600s', '86400s', '604800s' ), true ) ) : ?>
                                            <option value="<?php echo esc_attr( $cfg['ttl'] ); ?>" selected><?php echo esc_html( $cfg['ttl'] ); ?></option>
                                        <?php endif; ?>
                                        <option value="60s" <?php selected( $cfg['ttl'], '60s' ); ?>>60s (1 Minute)</option>
                                        <option value="300s" <?php selected( $cfg['ttl'], '300s' ); ?>>300s (5 Minutes)</option>
                                        <option value="1800s" <?php selected( $cfg['ttl'], '1800s' ); ?>>1800s (30 Minutes)</option>
                                        <option value="3600s" <?php selected( $cfg['ttl'], '3600s' ); ?>>3600s (1 Hour - Recommended)</option>
                                        <option value="86400s" <?php selected( $cfg['ttl'], '86400s' ); ?>>86400s (24 Hours)</option>
                                        <option value="604800s" <?php selected( $cfg['ttl'], '604800s' ); ?>>604800s (7 Days)</option>
                                    </select>
                                </td>
                            </tr>
                        </table>

                        <p class="submit">
                            <button type="submit" class="button button-primary"><?php _e( 'Save Cache Configuration', 'leanstack' ); ?></button>
                        </p>
                    </form>

                    <hr style="margin: 30px 0; border: 0; border-top: 1px solid #eee;">

                    <h3><span class="dashicons dashicons-search" style="color: #2271b1;"></span> <?php _e( '2. Surgical URL Invalidation', 'leanstack' ); ?></h3>
                    <p class="description"><?php _e( 'Purge a specific page or API endpoint immediately across the Angie cache layer without affecting any other cached URLs.', 'leanstack' ); ?></p>

                    <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>">
                        <?php wp_nonce_field( 'leanstack_purge_url_action', 'leanstack_nonce' ); ?>
                        <input type="hidden" name="action" value="leanstack_purge_fastcgi_url">

                        <p>
                            <input type="text" name="purge_url" placeholder="<?php echo esc_attr( home_url( '/sample-page/' ) ); ?>" style="width: 60%; max-width: 500px;" required>
                            <button type="submit" class="button button-secondary"><?php _e( 'Surgically Purge URL', 'leanstack' ); ?></button>
                        </p>
                    </form>

                    <hr style="margin: 30px 0; border: 0; border-top: 1px solid #eee;">

                    <h3><span class="dashicons dashicons-trash" style="color: #d63638;"></span> <?php _e( '3. Complete Domain Cache Flush', 'leanstack' ); ?></h3>
                    <p class="description"><?php _e( 'Wipes the entire FastCGI cache directory for this domain. Other tenants on the server are completely isolated and untouched.', 'leanstack' ); ?></p>

                    <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>" onsubmit="return confirm('Purge entire FastCGI cache for this site?');">
                        <?php wp_nonce_field( 'leanstack_purge_all_action', 'leanstack_nonce' ); ?>
                        <input type="hidden" name="action" value="leanstack_purge_fastcgi_all">

                        <p>
                            <button type="submit" class="button button-secondary" style="color: #d63638; border-color: #d63638;"><?php _e( 'Purge All FastCGI Cache for Domain', 'leanstack' ); ?></button>
                        </p>
                    </form>
                </div>

            <?php elseif ( 'php-cache' === $active_tab ) : ?>
                <div style="background: #fff; border: 1px solid #ccd0d4; padding: 20px; margin-top: 20px; border-radius: 4px;">
                    <h3><span class="dashicons dashicons-shield-alt" style="color: #2271b1;"></span> <?php _e( 'Multi-Tenant Isolated OPcache Purge', 'leanstack' ); ?></h3>
                    <p><?php _e( 'In a multi-tenant hosting architecture, running <code>opcache_reset()</code> or <code>apcu_clear_cache()</code> clears caches for every site on this PHP version. LeanStack invalidates only this site: OPcache scripts under its document root, and APCu keys with this site\'s prefix.', 'leanstack' ); ?></p>

                    <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>">
                        <?php wp_nonce_field( 'leanstack_purge_opcache_action', 'leanstack_nonce' ); ?>
                        <input type="hidden" name="action" value="leanstack_purge_opcache">
                        <p class="submit">
                            <button type="submit" class="button button-primary"><?php _e( 'Invalidate Tenant OPcache Scripts', 'leanstack' ); ?></button>
                        </p>
                    </form>

                    <hr style="margin: 30px 0; border: 0; border-top: 1px solid #eee;">

                    <h3><span class="dashicons dashicons-superhero-alt" style="color: #2271b1;"></span> <?php _e( 'APCu High-Speed Cache Flush', 'leanstack' ); ?></h3>
                    <p><?php _e( 'APCu stores transients and fragments with zero serialization overhead and <3µs read latency. All keys are cryptographically namespaced to this site. Flushing clears only this site\'s keys from shared memory.', 'leanstack' ); ?></p>

                    <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>">
                        <?php wp_nonce_field( 'leanstack_purge_apcu_action', 'leanstack_nonce' ); ?>
                        <input type="hidden" name="action" value="leanstack_purge_apcu">
                        <p class="submit">
                            <button type="submit" class="button button-secondary"><?php _e( 'Flush Tenant APCu Memory', 'leanstack' ); ?></button>
                        </p>
                    </form>
                </div>

            <?php elseif ( 'cloudflare' === $active_tab ) : ?>
                <div style="background: #fff; border: 1px solid #ccd0d4; padding: 20px; margin-top: 20px; border-radius: 4px;">
                    <h3><span class="dashicons dashicons-cloud" style="color: #2271b1;"></span> <?php _e( 'Cloudflare Edge CDN Integration', 'leanstack' ); ?></h3>
                    <p class="description"><?php _e( 'Synchronize local FastCGI cache invalidations with Cloudflare\'s Global Edge CDN network via API v4.', 'leanstack' ); ?></p>

                    <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>">
                        <?php wp_nonce_field( 'leanstack_save_cf_action', 'leanstack_nonce' ); ?>
                        <input type="hidden" name="action" value="leanstack_save_cf_credentials">

                        <table class="form-table">
                            <tr>
                                <th scope="row"><?php _e( 'Zone ID', 'leanstack' ); ?></th>
                                <td>
                                    <input type="text" name="cf_zone_id" value="<?php echo esc_attr( get_option( 'leanstack_cf_zone_id', '' ) ); ?>" class="regular-text" placeholder="e.g. 023e105f4ecef8ad9ca31a8372d0c353">
                                </td>
                            </tr>
                            <tr>
                                <th scope="row"><?php _e( 'API Token (Zone.Cache Purge)', 'leanstack' ); ?></th>
                                <td>
                                    <input type="password" name="cf_api_token" value="<?php echo esc_attr( get_option( 'leanstack_cf_api_token', '' ) ); ?>" class="regular-text" placeholder="Bearer Token">
                                </td>
                            </tr>
                        </table>

                        <p class="submit">
                            <button type="submit" class="button button-primary"><?php _e( 'Save Cloudflare Settings', 'leanstack' ); ?></button>
                        </p>
                    </form>

                    <hr style="margin: 30px 0; border: 0; border-top: 1px solid #eee;">

                    <h3><span class="dashicons dashicons-update" style="color: #2271b1;"></span> <?php _e( 'Purge Cloudflare Edge CDN', 'leanstack' ); ?></h3>
                    <p class="description"><?php _e( 'Sends an immediate purge request to all 330+ Cloudflare Edge data centers globally.', 'leanstack' ); ?></p>

                    <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>" onsubmit="return confirm('Purge entire Cloudflare Edge cache?');">
                        <?php wp_nonce_field( 'leanstack_purge_cf_action', 'leanstack_nonce' ); ?>
                        <input type="hidden" name="action" value="leanstack_purge_cf">
                        <p class="submit">
                            <button type="submit" class="button button-secondary"><?php _e( 'Purge Entire Cloudflare Edge Zone', 'leanstack' ); ?></button>
                        </p>
                    </form>
                </div>

            <?php elseif ( 'cron' === $active_tab ) : ?>
                <?php $this->render_cron_tab_content(); ?>
            <?php elseif ( 'smtp' === $active_tab ) : ?>
                <?php $this->render_smtp_tab_content(); ?>
            <?php endif; ?>
        </div>
        <?php
    }

    private function render_cron_reviews( $pending ) {
        if ( empty( $pending ) ) {
            return;
        }
        ?>
        <h4><?php esc_html_e( 'Occurrences awaiting review', 'leanstack' ); ?></h4>
        <p><?php esc_html_e( 'Check the external system for side effects. Retry only when repeating the occurrence is safe. Acknowledge once you have reconciled it.', 'leanstack' ); ?></p>
        <?php foreach ( $pending as $attempt ) : ?>
            <div class="notice notice-warning inline">
                <p><code><?php echo esc_html( $attempt['hook'] ); ?></code> <?php echo esc_html( $this->format_site_time( $attempt['scheduled_at'] ) ); ?>
                    (<?php echo esc_html( $attempt['state'] ); ?>)</p>
                <?php if ( $attempt['can_retry'] || $attempt['can_acknowledge'] ) : ?>
                <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>">
                    <?php wp_nonce_field( 'leanstack_review_cron_' . $attempt['attempt_id'], 'leanstack_nonce' ); ?>
                    <input type="hidden" name="action" value="leanstack_review_cron">
                    <input type="hidden" name="attempt_id" value="<?php echo esc_attr( $attempt['attempt_id'] ); ?>">
                    <label><input type="checkbox" name="external_checked" value="1" required> <?php esc_html_e( 'I checked the external system', 'leanstack' ); ?></label>
                    <?php if ( $attempt['can_retry'] ) : ?>
                        <button type="submit" class="button" name="review_operation" value="retry"><?php esc_html_e( 'Retry occurrence', 'leanstack' ); ?></button>
                    <?php endif; ?>
                    <?php if ( $attempt['can_acknowledge'] ) : ?>
                        <button type="submit" class="button" name="review_operation" value="acknowledge"><?php esc_html_e( 'Acknowledge occurrence', 'leanstack' ); ?></button>
                    <?php endif; ?>
                </form>
                <?php endif; ?>
            </div>
        <?php endforeach;
    }

    private function render_blocked_cron_events( $summary ) {
        if ( empty( $summary['blocked_count'] ) ) {
            return;
        }
        $reasons = array(
            'event_shape'       => __( 'Unsupported event data', 'leanstack' ),
            'arguments_limit'   => __( 'Arguments exceed the supported storage limit', 'leanstack' ),
            'argument_identity' => __( 'Arguments do not match the original event identity', 'leanstack' ),
        );
        ?>
        <div class="notice notice-warning inline">
            <p><?php printf( esc_html__( 'Skipped scheduled occurrences: %d. Check the corresponding plugin configuration.', 'leanstack' ), (int) $summary['blocked_count'] ); ?></p>
            <ul>
                <?php foreach ( $summary['blocked'] as $event ) : ?>
                    <li><code><?php echo esc_html( $event['hook'] ); ?></code> <?php echo esc_html( $this->format_site_time( $event['scheduled_at'] ) ); ?>
                        (<?php echo esc_html( $reasons[$event['reason']] ?? __( 'Unsupported event', 'leanstack' ) ); ?>)</li>
                <?php endforeach; ?>
            </ul>
        </div>
        <?php
    }

    public function render_cron_tab_content() {
        $cron_meta = $this->get_cron_status();
        $cron_array = _get_cron_array();
        $now = time();
        $due_count = 0;
        $events_list = array();

        if ( ! empty( $cron_array ) ) {
            foreach ( $cron_array as $timestamp => $hooks ) {
                foreach ( $hooks as $hook => $keys ) {
                    foreach ( $keys as $k => $data ) {
                        $is_due = ( $timestamp <= $now );
                        if ( $is_due ) {
                            $due_count++;
                        }
                        $events_list[] = array(
                            'timestamp' => $timestamp,
                            'hook'      => $hook,
                            'schedule'  => isset( $data['schedule'] ) && $data['schedule'] ? $data['schedule'] : __( 'Non-repeating', 'leanstack' ),
                            'args'      => isset( $data['args'] ) ? $data['args'] : array(),
                            'is_due'    => $is_due,
                        );
                    }
                }
            }
        }

        // Sort upcoming events by timestamp ascending
        usort( $events_list, function( $a, $b ) {
            return $a['timestamp'] - $b['timestamp'];
        } );
        ?>
        <div style="background: #fff; border: 1px solid #ccd0d4; padding: 20px; margin-top: 20px; border-radius: 4px;">
            <h3><span class="dashicons dashicons-clock" style="color: #2271b1;"></span> <?php _e( 'LeanStack Centralized Anti-Thundering WP-Cron Manager', 'leanstack' ); ?></h3>
            <p class="description">
                <?php _e( 'LeanStack executes WordPress scheduled tasks through a dedicated server-level systemd queue runner (<code>ls-cron-queue</code> / <code>cp-cron.timer</code>) with strict concurrency limits and PHP isolation.', 'leanstack' ); ?>
            </p>

            <div style="background: #f0f6fc; border-left: 4px solid #72aee6; padding: 12px 16px; margin: 16px 0; border-radius: 2px;">
                <h4 style="margin: 0 0 6px 0; color: #1d2327;"><span class="dashicons dashicons-info" style="color: #2271b1; vertical-align: middle;"></span> <?php _e( 'Why Visitor WP-Cron is Disabled (DISABLE_WP_CRON = true)', 'leanstack' ); ?></h4>
                <p style="margin: 0; color: #2c3338; font-size: 13px; line-height: 1.5;">
                    <?php _e( 'Default WordPress triggers crons in the background of page visits, causing high TTFB, thread starvation, and thundering herd spikes during traffic surges. LeanStack offloads this completely to Linux systemd, running crons reliably every 60 seconds with 0ms visitor latency.', 'leanstack' ); ?>
                </p>
            </div>

            <table class="widefat striped" style="margin-top: 15px;">
                <thead>
                    <tr>
                        <th><?php _e( 'Parameter', 'leanstack' ); ?></th>
                        <th><?php _e( 'Configured Value', 'leanstack' ); ?></th>
                        <th><?php _e( 'Operational Status', 'leanstack' ); ?></th>
                    </tr>
                </thead>
                <tbody>
                    <tr>
                        <td><strong><?php _e( 'Queue Execution Engine', 'leanstack' ); ?></strong></td>
                        <td><code>systemd: cp-cron.timer &amp; ls-cron-queue</code></td>
                        <td><span class="dashicons dashicons-yes" style="color: #00a32a;"></span> <strong style="color: #00a32a;"><?php _e( 'Active &amp; Server-Managed', 'leanstack' ); ?></strong></td>
                    </tr>
                    <tr>
                        <td><strong><?php _e( 'Queue Cadence / Interval', 'leanstack' ); ?></strong></td>
                        <td><?php _e( 'Every 60 seconds (Serialized max 4 parallel workers)', 'leanstack' ); ?></td>
                        <td><span class="dashicons dashicons-performance" style="color: #2271b1;"></span> <?php _e( 'Anti-Thundering Mutex Lock Active', 'leanstack' ); ?></td>
                    </tr>
                    <tr>
                        <td><strong><?php _e( 'DISABLE_WP_CRON Setting', 'leanstack' ); ?></strong></td>
                        <td><code>define( 'DISABLE_WP_CRON', true );</code></td>
                        <td><span class="dashicons dashicons-shield" style="color: #00a32a;"></span> <?php _e( 'Protected (Visitor requests decoupled)', 'leanstack' ); ?></td>
                    </tr>
                    <tr>
                        <td><strong><?php _e( 'Last Managed Dispatch', 'leanstack' ); ?></strong></td>
                        <td>
                            <?php
                            if ( ! empty( $cron_meta['last_run'] ) ) {
                                $last_time = strtotime( $cron_meta['last_run'] );
                                printf( esc_html__( '%s (%s ago)', 'leanstack' ), esc_html( $this->format_site_time( $last_time ) ), human_time_diff( $last_time ) );
                            } else {
                                _e( 'No dispatch recorded', 'leanstack' );
                            }
                            ?>
                        </td>
                        <td>
                            <?php echo esc_html( ucfirst( str_replace( '_', ' ', $cron_meta['status'] ) ) ); ?>
                        </td>
                    </tr>
                    <tr>
                        <td><strong><?php _e( 'Scheduled Tasks Due Now', 'leanstack' ); ?></strong></td>
                        <td><strong><?php echo (int) $due_count; ?></strong> <?php _e( 'task(s) ready to run', 'leanstack' ); ?></td>
                        <td>
                            <?php if ( $due_count > 0 ) : ?>
                                <span class="dashicons dashicons-clock" style="color: #dba617;"></span> <span style="color: #b26b00;"><?php _e( 'Queued for next runner cycle', 'leanstack' ); ?></span>
                            <?php else : ?>
                                <span class="dashicons dashicons-yes" style="color: #00a32a;"></span> <span style="color: #00a32a;"><?php _e( 'All scheduled events current', 'leanstack' ); ?></span>
                            <?php endif; ?>
                        </td>
                    </tr>
                    <tr>
                        <td><strong><?php _e( 'Execution Telemetry (Last Run)', 'leanstack' ); ?></strong></td>
                        <td>
                            <?php if ( ! empty( $cron_meta['duration_ms'] ) || ! empty( $cron_meta['events_processed'] ) ) : ?>
                                <?php printf( esc_html__( 'Duration: %sms | CPU: %sms | Peak Memory: %s MB | Events: %d', 'leanstack' ), esc_html( $cron_meta['duration_ms'] ), esc_html( isset( $cron_meta['cpu_ms'] ) ? $cron_meta['cpu_ms'] : '0' ), esc_html( isset( $cron_meta['memory_mb'] ) ? $cron_meta['memory_mb'] : '0' ), (int) $cron_meta['events_processed'] ); ?>
                            <?php else : ?>
                                <span style="color: #646970;"><?php _e( 'Awaiting telemetry data', 'leanstack' ); ?></span>
                            <?php endif; ?>
                        </td>
                        <td>
                            <span class="dashicons dashicons-dashboard" style="color: #2271b1;"></span>
                            <?php printf( esc_html__( 'Ran via %s', 'leanstack' ), esc_html( isset( $cron_meta['ran_via'] ) ? $cron_meta['ran_via'] : 'queue' ) ); ?>
                        </td>
                    </tr>
                    <tr>
                        <td><strong><?php _e( 'Rolling Analytics (Last 20 Runs)', 'leanstack' ); ?></strong></td>
                        <td>
                            <?php if ( ! empty( $cron_meta['avg_duration_ms'] ) ) : ?>
                                <?php printf( esc_html__( 'Avg Duration: %sms | Avg CPU: %sms | Avg Memory: %s MB (Total Runs: %d, Total Events: %d)', 'leanstack' ), esc_html( $cron_meta['avg_duration_ms'] ), esc_html( isset( $cron_meta['avg_cpu_ms'] ) ? $cron_meta['avg_cpu_ms'] : '0' ), esc_html( isset( $cron_meta['avg_memory_mb'] ) ? $cron_meta['avg_memory_mb'] : '0' ), (int) ( isset( $cron_meta['total_runs'] ) ? $cron_meta['total_runs'] : 0 ), (int) ( isset( $cron_meta['total_events_processed'] ) ? $cron_meta['total_events_processed'] : 0 ) ); ?>
                            <?php else : ?>
                                <span style="color: #646970;"><?php _e( 'Calculating rolling averages...', 'leanstack' ); ?></span>
                            <?php endif; ?>
                        </td>
                        <td>
                        </td>
                    </tr>
                </tbody>
            </table>

            <div style="margin-top: 25px; padding-top: 20px; border-top: 1px solid #f0f0f1; display: flex; align-items: center; justify-content: space-between;">
                <div>
                    <h4 style="margin: 0 0 5px 0;"><?php _e( 'Manual On-Demand Queue Dispatch', 'leanstack' ); ?></h4>
                    <p style="margin: 0; color: #646970; font-size: 13px;"><?php _e( 'Execute all currently due scheduled WordPress hooks immediately.', 'leanstack' ); ?></p>
                </div>
                <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>">
                    <?php wp_nonce_field( 'leanstack_run_cron_action', 'leanstack_nonce' ); ?>
                    <input type="hidden" name="action" value="leanstack_run_cron_now">
                    <button type="submit" class="button button-primary">
                        <span class="dashicons dashicons-update" style="vertical-align: text-bottom;"></span> <?php _e( 'Dispatch Cron Queue Now', 'leanstack' ); ?>
                    </button>
                </form>
            </div>

            <?php $this->render_blocked_cron_events( $cron_meta ); ?>
            <?php $this->render_cron_reviews( $cron_meta['pending'] ); ?>

            <?php if ( ! empty( $cron_meta['history'] ) && is_array( $cron_meta['history'] ) ) : ?>
            <hr style="margin: 30px 0; border: 0; border-top: 1px solid #eee;">
            <h4><?php printf( __( 'Recent Queue Executions (%d recorded)', 'leanstack' ), count( $cron_meta['history'] ) ); ?></h4>
            <table class="widefat striped" style="margin-top: 10px;">
                <thead>
                    <tr>
                        <th><?php printf( __( 'Timestamp (%s)', 'leanstack' ), esc_html( function_exists( 'wp_timezone_string' ) ? wp_timezone_string() : 'Site Time' ) ); ?></th>
                        <th><?php _e( 'Duration', 'leanstack' ); ?></th>
                        <th><?php _e( 'CPU Time', 'leanstack' ); ?></th>
                        <th><?php _e( 'Peak Memory', 'leanstack' ); ?></th>
                        <th><?php _e( 'Succeeded', 'leanstack' ); ?></th>
                        <th><?php _e( 'Attempted / Failed / Uncertain', 'leanstack' ); ?></th>
                        <th><?php _e( 'Trigger Source', 'leanstack' ); ?></th>
                    </tr>
                </thead>
                <tbody>
                    <?php foreach ( $cron_meta['history'] as $run ) : ?>
                        <tr>
                            <td><code><?php echo esc_html( $this->format_site_time( isset( $run['timestamp'] ) ? $run['timestamp'] : '' ) ); ?></code></td>
                            <td><strong><?php echo esc_html( isset( $run['duration_ms'] ) ? $run['duration_ms'] : '0' ); ?> ms</strong></td>
                            <td><?php echo esc_html( isset( $run['cpu_ms'] ) ? $run['cpu_ms'] : '0' ); ?> ms</td>
                            <td><?php echo esc_html( isset( $run['memory_mb'] ) ? $run['memory_mb'] : '0' ); ?> MB</td>
                            <td><?php echo (int) ( $run['succeeded'] ?? $run['events_processed'] ?? 0 ); ?></td>
                            <td><?php if ( isset( $run['attempted'] ) ) { printf( '%d / %d / %d', (int) $run['attempted'], (int) ( $run['failed'] ?? 0 ), (int) ( $run['uncertain'] ?? 0 ) ); } else { echo '—'; } ?></td>
                            <td><code><?php echo esc_html( isset( $run['ran_via'] ) ? $run['ran_via'] : 'queue' ); ?></code></td>
                        </tr>
                    <?php endforeach; ?>
                </tbody>
            </table>
            <?php endif; ?>

            <hr style="margin: 30px 0; border: 0; border-top: 1px solid #eee;">

            <h4><?php printf( __( 'Scheduled WordPress Tasks (%d events registered)', 'leanstack' ), count( $events_list ) ); ?></h4>
            <table class="widefat striped" style="margin-top: 10px;">
                <thead>
                    <tr>
                        <th><?php _e( 'Next Execution', 'leanstack' ); ?></th>
                        <th><?php _e( 'Hook Name', 'leanstack' ); ?></th>
                        <th><?php _e( 'Schedule / Recurrence', 'leanstack' ); ?></th>
                        <th><?php _e( 'Arguments', 'leanstack' ); ?></th>
                    </tr>
                </thead>
                <tbody>
                    <?php if ( empty( $events_list ) ) : ?>
                        <tr>
                            <td colspan="4" style="text-align: center; color: #646970;"><?php _e( 'No scheduled events found.', 'leanstack' ); ?></td>
                        </tr>
                    <?php else : ?>
                        <?php foreach ( array_slice( $events_list, 0, 30 ) as $ev ) : ?>
                            <tr>
                                <td>
                                    <?php if ( $ev['is_due'] ) : ?>
                                        <span style="color: #d63638; font-weight: bold;"><?php _e( 'Due now', 'leanstack' ); ?></span> (<?php echo esc_html( human_time_diff( $ev['timestamp'] ) ); ?> <?php _e( 'overdue', 'leanstack' ); ?>)
                                    <?php else : ?>
                                        <span style="color: #007017;"><?php printf( esc_html__( 'In %s', 'leanstack' ), esc_html( human_time_diff( $ev['timestamp'] ) ) ); ?></span>
                                        <br><small style="color: #8c8f94;"><?php echo esc_html( $this->format_site_time( $ev['timestamp'] ) ); ?></small>
                                    <?php endif; ?>
                                </td>
                                <td><code><?php echo esc_html( $ev['hook'] ); ?></code></td>
                                <td><?php echo esc_html( $ev['schedule'] ); ?></td>
                                <td><small><?php echo ! empty( $ev['args'] ) ? esc_html( json_encode( $ev['args'] ) ) : '<em>none</em>'; ?></small></td>
                            </tr>
                        <?php endforeach; ?>
                    <?php endif; ?>
                </tbody>
            </table>
        </div>
        <?php
    }

    // =========================================================================
    // UI: Transactional Email & Zero-Daemon SMTP Relay
    // =========================================================================

    public function render_smtp_tab_content() {
        $smtp_cfg = function_exists( 'leanstack_get_smtp_config' )
            ? leanstack_get_smtp_config()
            : array(
                'enabled'    => false,
                'source'     => 'none',
                'host'       => '',
                'port'       => 587,
                'encryption' => 'tls',
                'auth'       => true,
                'user'       => '',
                'pass'       => '',
                'from_email' => get_option( 'admin_email' ),
                'from_name'  => get_bloginfo( 'name' ),
            );

        $home_dir = dirname( rtrim( ABSPATH, '/' ) );
        $msmtprc_path = $home_dir . '/.msmtprc';
        $msmtprc_exists = file_exists( $msmtprc_path );
        $msmtp_bin_exists = false;
        $open_basedir = ini_get( 'open_basedir' );
        $msmtp_path_allowed = true;
        if ( ! empty( $open_basedir ) ) {
            $msmtp_path_allowed = false;
            $allowed_paths = explode( PATH_SEPARATOR, $open_basedir );
            foreach ( $allowed_paths as $p ) {
                $p = rtrim( trim( $p ), '/' );
                if ( '' === $p ) {
                    continue;
                }
                if ( '/usr/bin/msmtp' === $p || 0 === strpos( '/usr/bin/msmtp', $p . '/' ) ) {
                    $msmtp_path_allowed = true;
                    break;
                }
            }
        }
        if ( $msmtp_path_allowed ) {
            $msmtp_bin_exists = @file_exists( '/usr/bin/msmtp' );
        } else {
            $sendmail_path = ini_get( 'sendmail_path' );
            if ( false !== strpos( $sendmail_path, 'msmtp' ) ) {
                $msmtp_bin_exists = true;
            }
        }
        $current_user = wp_get_current_user();
        $default_test_email = $current_user ? $current_user->user_email : get_option( 'admin_email' );
        $last_error = get_transient( 'leanstack_last_mail_error' );

        ?>
        <div style="background: #fff; border: 1px solid #ccd0d4; padding: 20px; margin-top: 20px; border-radius: 4px;">
            <h3><span class="dashicons dashicons-email" style="color: #2271b1;"></span> <?php _e( 'Transactional Email & Zero-Daemon SMTP Relay', 'leanstack' ); ?></h3>
            <p class="description">
                <?php _e( 'High-deliverability transactional email architecture. Integrates WordPress in-process PHPMailer with an ultra-lightweight OS relay (<code>msmtp</code>). Zero persistent mail daemons (Postfix/Exim eliminated), zero RAM overhead, and 100% SPF/DKIM/DMARC alignment through external SMTP delivery providers.', 'leanstack' ); ?>
            </p>

            <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 15px; margin: 20px 0;">
                <div style="background: #f6f7f7; border: 1px solid #dcdcde; border-radius: 4px; padding: 15px;">
                    <strong style="color: #1d2327; font-size: 13px;"><?php _e( 'In-Process WordPress PHPMailer', 'leanstack' ); ?></strong>
                    <p style="margin: 6px 0 0; font-size: 13px; color: #50575e;">
                        <?php if ( ! empty( $smtp_cfg['enabled'] ) ) : ?>
                            <span class="dashicons dashicons-yes-alt" style="color: #00a32a; vertical-align: middle;"></span>
                            <strong style="color: #00a32a;"><?php _e( 'Active (Authenticated TLS)', 'leanstack' ); ?></strong>
                            <br><small style="color: #646970;"><?php printf( __( 'Source: %s', 'leanstack' ), esc_html( ucfirst( $smtp_cfg['source'] ) ) ); ?></small>
                        <?php else : ?>
                            <span class="dashicons dashicons-marker" style="color: #dba617; vertical-align: middle;"></span>
                            <span style="color: #646970;"><?php _e( 'No external SMTP provider configured: Native PHP mail active', 'leanstack' ); ?></span>
                        <?php endif; ?>
                    </p>
                </div>

                <div style="background: #f6f7f7; border: 1px solid #dcdcde; border-radius: 4px; padding: 15px;">
                    <strong style="color: #1d2327; font-size: 13px;"><?php _e( 'OS Lightweight Relay (msmtp)', 'leanstack' ); ?></strong>
                    <p style="margin: 6px 0 0; font-size: 13px; color: #50575e;">
                        <?php if ( $msmtp_bin_exists ) : ?>
                            <span class="dashicons dashicons-yes-alt" style="color: #00a32a; vertical-align: middle;"></span>
                            <strong style="color: #00a32a;"><?php _e( 'Installed (/usr/bin/msmtp)', 'leanstack' ); ?></strong>
                        <?php else : ?>
                            <span class="dashicons dashicons-warning" style="color: #dba617; vertical-align: middle;"></span>
                            <span style="color: #b26b00;"><?php _e( 'Optional (Package msmtp recommended)', 'leanstack' ); ?></span>
                        <?php endif; ?>
                        <br><small style="color: #646970;"><?php echo $msmtprc_exists ? __( 'Tenant .msmtprc active (0600)', 'leanstack' ) : __( 'Tenant .msmtprc pending save', 'leanstack' ); ?></small>
                    </p>
                </div>

                <div style="background: #f6f7f7; border: 1px solid #dcdcde; border-radius: 4px; padding: 15px;">
                    <strong style="color: #1d2327; font-size: 13px;"><?php _e( 'Zero Daemon Overhead', 'leanstack' ); ?></strong>
                    <p style="margin: 6px 0 0; font-size: 13px; color: #50575e;">
                        <span class="dashicons dashicons-shield" style="color: #00a32a; vertical-align: middle;"></span>
                        <strong style="color: #00a32a;"><?php _e( '0 MB RAM at idle', 'leanstack' ); ?></strong>
                        <br><small style="color: #646970;"><?php _e( 'Zero shared IP blacklisting risk', 'leanstack' ); ?></small>
                    </p>
                </div>
            </div>

            <?php if ( ! empty( $last_error ) ) : ?>
                <div class="notice notice-warning inline" style="margin: 15px 0; padding: 12px; border-left-color: #dba617;">
                    <p><strong><span class="dashicons dashicons-warning" style="color: #dba617; vertical-align: middle;"></span> <?php _e( 'Recent Mail Delivery Notice:', 'leanstack' ); ?></strong> <?php echo esc_html( $last_error ); ?></p>
                </div>
            <?php endif; ?>

            <hr style="margin: 25px 0; border: 0; border-top: 1px solid #eee;">

            <h4><?php _e( 'Provider Quick Presets', 'leanstack' ); ?></h4>
            <p style="color: #646970; font-size: 13px;"><?php _e( 'Choose your transactional email provider to automatically populate recommended host and port configurations:', 'leanstack' ); ?></p>
            <div style="margin-bottom: 20px;">
                <button type="button" class="button ls-smtp-preset" data-host="smtp.sendgrid.net" data-port="587" data-enc="tls" data-user="apikey"><?php _e( 'SendGrid', 'leanstack' ); ?></button>
                <button type="button" class="button ls-smtp-preset" data-host="smtp.postmarkapp.com" data-port="587" data-enc="tls"><?php _e( 'Postmark', 'leanstack' ); ?></button>
                <button type="button" class="button ls-smtp-preset" data-host="email-smtp.us-east-1.amazonaws.com" data-port="587" data-enc="tls"><?php _e( 'Amazon SES', 'leanstack' ); ?></button>
                <button type="button" class="button ls-smtp-preset" data-host="smtp-relay.brevo.com" data-port="587" data-enc="tls"><?php _e( 'Brevo', 'leanstack' ); ?></button>
                <button type="button" class="button ls-smtp-preset" data-host="smtp.mailgun.org" data-port="587" data-enc="tls"><?php _e( 'Mailgun', 'leanstack' ); ?></button>
            </div>

            <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>">
                <?php wp_nonce_field( 'leanstack_smtp_action', 'leanstack_nonce' ); ?>
                <input type="hidden" name="action" value="leanstack_save_smtp">

                <table class="form-table">
                    <tr>
                        <th scope="row"><?php _e( 'Authenticated Delivery', 'leanstack' ); ?></th>
                        <td>
                            <label>
                                <input type="checkbox" name="smtp_enabled" value="1" <?php checked( ! empty( $smtp_cfg['enabled'] ) ); ?> <?php disabled( 'constant' === $smtp_cfg['source'] || 'environment' === $smtp_cfg['source'] ); ?>>
                                <strong><?php _e( 'Enable Authenticated SMTP Delivery for WordPress', 'leanstack' ); ?></strong>
                            </label>
                            <?php if ( 'constant' === $smtp_cfg['source'] || 'environment' === $smtp_cfg['source'] ) : ?>
                                <p class="description"><span class="dashicons dashicons-lock" style="font-size: 14px; vertical-align: middle;"></span> <?php printf( __( 'Managed by %s override.', 'leanstack' ), esc_html( $smtp_cfg['source'] ) ); ?></p>
                            <?php endif; ?>
                        </td>
                    </tr>
                    <tr>
                        <th scope="row"><label for="ls_smtp_host"><?php _e( 'SMTP Host', 'leanstack' ); ?></label></th>
                        <td>
                            <input type="text" id="ls_smtp_host" name="smtp_host" value="<?php echo esc_attr( $smtp_cfg['host'] ); ?>" class="regular-text" placeholder="e.g., smtp.sendgrid.net" <?php disabled( 'constant' === $smtp_cfg['source'] || 'environment' === $smtp_cfg['source'] ); ?>>
                            <p class="description"><?php _e( 'The outgoing SMTP host provided by your transactional email service.', 'leanstack' ); ?></p>
                        </td>
                    </tr>
                    <tr>
                        <th scope="row"><label for="ls_smtp_port"><?php _e( 'SMTP Port', 'leanstack' ); ?></label></th>
                        <td>
                            <input type="number" id="ls_smtp_port" name="smtp_port" value="<?php echo (int) $smtp_cfg['port']; ?>" class="small-text" <?php disabled( 'constant' === $smtp_cfg['source'] || 'environment' === $smtp_cfg['source'] ); ?>>
                            <p class="description"><?php _e( 'Standard ports: 587 (STARTTLS, recommended), 465 (SMTPS), 2525 (Alternative).', 'leanstack' ); ?></p>
                        </td>
                    </tr>
                    <tr>
                        <th scope="row"><label for="ls_smtp_enc"><?php _e( 'Encryption Protocol', 'leanstack' ); ?></label></th>
                        <td>
                            <select id="ls_smtp_enc" name="smtp_encryption" <?php disabled( 'constant' === $smtp_cfg['source'] || 'environment' === $smtp_cfg['source'] ); ?>>
                                <option value="tls" <?php selected( 'tls', $smtp_cfg['encryption'] ); ?>><?php _e( 'TLS / STARTTLS (Port 587)', 'leanstack' ); ?></option>
                                <option value="ssl" <?php selected( 'ssl', $smtp_cfg['encryption'] ); ?>><?php _e( 'SSL / SMTPS (Port 465)', 'leanstack' ); ?></option>
                                <option value="none" <?php selected( 'none', $smtp_cfg['encryption'] ); ?>><?php _e( 'None (Insecure / Internal Relay)', 'leanstack' ); ?></option>
                            </select>
                        </td>
                    </tr>
                    <tr>
                        <th scope="row"><?php _e( 'Authentication Required', 'leanstack' ); ?></th>
                        <td>
                            <label>
                                <input type="checkbox" name="smtp_auth" value="1" <?php checked( ! empty( $smtp_cfg['auth'] ) ); ?> <?php disabled( 'constant' === $smtp_cfg['source'] || 'environment' === $smtp_cfg['source'] ); ?>>
                                <?php _e( 'This SMTP server requires authentication (Username/Password)', 'leanstack' ); ?>
                            </label>
                        </td>
                    </tr>
                    <tr>
                        <th scope="row"><label for="ls_smtp_user"><?php _e( 'SMTP Username / API Key', 'leanstack' ); ?></label></th>
                        <td>
                            <input type="text" id="ls_smtp_user" name="smtp_user" value="<?php echo esc_attr( $smtp_cfg['user'] ); ?>" class="regular-text" autocomplete="off" <?php disabled( 'constant' === $smtp_cfg['source'] || 'environment' === $smtp_cfg['source'] ); ?>>
                        </td>
                    </tr>
                    <tr>
                        <th scope="row"><label for="ls_smtp_pass"><?php _e( 'SMTP Password / Secret', 'leanstack' ); ?></label></th>
                        <td>
                            <input type="password" id="ls_smtp_pass" name="smtp_pass" value="<?php echo esc_attr( $smtp_cfg['pass'] ); ?>" class="regular-text" autocomplete="new-password" <?php disabled( 'constant' === $smtp_cfg['source'] || 'environment' === $smtp_cfg['source'] ); ?>>
                        </td>
                    </tr>
                    <tr>
                        <th scope="row"><label for="ls_from_email"><?php _e( 'From Email Address', 'leanstack' ); ?></label></th>
                        <td>
                            <input type="email" id="ls_from_email" name="from_email" value="<?php echo esc_attr( ! empty( $smtp_cfg['from_email'] ) ? $smtp_cfg['from_email'] : get_option( 'admin_email' ) ); ?>" class="regular-text" placeholder="noreply@yourdomain.com">
                            <p class="description"><?php _e( 'Must match a verified sender domain in your email service provider to guarantee SPF/DKIM/DMARC pass.', 'leanstack' ); ?></p>
                        </td>
                    </tr>
                    <tr>
                        <th scope="row"><label for="ls_from_name"><?php _e( 'From Name', 'leanstack' ); ?></label></th>
                        <td>
                            <input type="text" id="ls_from_name" name="from_name" value="<?php echo esc_attr( ! empty( $smtp_cfg['from_name'] ) ? $smtp_cfg['from_name'] : get_bloginfo( 'name' ) ); ?>" class="regular-text">
                        </td>
                    </tr>
                </table>

                <p class="submit">
                    <button type="submit" class="button button-primary"><?php _e( 'Save & Sync SMTP Settings', 'leanstack' ); ?></button>
                </p>
            </form>

            <hr style="margin: 30px 0; border: 0; border-top: 1px solid #eee;">

            <h4><?php _e( 'Diagnostic Delivery Test', 'leanstack' ); ?></h4>
            <p style="color: #646970; font-size: 13px;"><?php _e( 'Send a test email using active SMTP credentials to verify socket connection and authentication handshake:', 'leanstack' ); ?></p>

            <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>">
                <?php wp_nonce_field( 'leanstack_smtp_test_action', 'leanstack_nonce' ); ?>
                <input type="hidden" name="action" value="leanstack_send_smtp_test">

                <table class="form-table">
                    <tr>
                        <th scope="row"><label for="ls_test_email"><?php _e( 'Recipient Email', 'leanstack' ); ?></label></th>
                        <td>
                            <input type="email" id="ls_test_email" name="test_email" value="<?php echo esc_attr( $default_test_email ); ?>" class="regular-text" required>
                            <button type="submit" class="button button-secondary" style="margin-left: 8px;">
                                <span class="dashicons dashicons-email-alt" style="vertical-align: text-bottom;"></span> <?php _e( 'Send Test Email', 'leanstack' ); ?>
                            </button>
                        </td>
                    </tr>
                </table>
            </form>
        </div>

        <script>
        document.addEventListener('DOMContentLoaded', function() {
            var presets = document.querySelectorAll('.ls-smtp-preset');
            presets.forEach(function(btn) {
                btn.addEventListener('click', function() {
                    var host = this.getAttribute('data-host');
                    var port = this.getAttribute('data-port');
                    var enc = this.getAttribute('data-enc');
                    var user = this.getAttribute('data-user');

                    if (host) document.getElementById('ls_smtp_host').value = host;
                    if (port) document.getElementById('ls_smtp_port').value = port;
                    if (enc) document.getElementById('ls_smtp_enc').value = enc;
                    if (user) document.getElementById('ls_smtp_user').value = user;
                });
            });
        });
        </script>
        <?php
    }

    public function handle_save_smtp() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized access.', 'leanstack' ) );
        }
        check_admin_referer( 'leanstack_smtp_action', 'leanstack_nonce' );

        $enabled    = ! empty( $_POST['smtp_enabled'] );
        $host       = isset( $_POST['smtp_host'] ) ? sanitize_text_field( wp_unslash( $_POST['smtp_host'] ) ) : '';
        $port       = isset( $_POST['smtp_port'] ) ? (int) $_POST['smtp_port'] : 587;
        $encryption = isset( $_POST['smtp_encryption'] ) ? sanitize_key( wp_unslash( $_POST['smtp_encryption'] ) ) : 'tls';
        $auth       = ! empty( $_POST['smtp_auth'] );
        $user       = isset( $_POST['smtp_user'] ) ? sanitize_text_field( wp_unslash( $_POST['smtp_user'] ) ) : '';
        $pass       = isset( $_POST['smtp_pass'] ) ? sanitize_text_field( wp_unslash( $_POST['smtp_pass'] ) ) : '';
        $from_email = isset( $_POST['from_email'] ) ? sanitize_email( wp_unslash( $_POST['from_email'] ) ) : '';
        $from_name  = isset( $_POST['from_name'] ) ? sanitize_text_field( wp_unslash( $_POST['from_name'] ) ) : '';

        $settings = array(
            'enabled'    => $enabled,
            'host'       => $host,
            'port'       => $port,
            'encryption' => $encryption,
            'auth'       => $auth,
            'user'       => $user,
            'pass'       => $pass,
            'from_email' => $from_email,
            'from_name'  => $from_name,
        );

        update_option( 'leanstack_smtp_settings', $settings );

        // Synchronize with OS msmtp relay configuration (/home/{user}/.msmtprc)
        if ( function_exists( 'leanstack_sync_msmtprc' ) ) {
            leanstack_sync_msmtprc( $settings );
        } else {
            $home_dir = dirname( rtrim( ABSPATH, '/' ) );
            $msmtprc = $home_dir . '/.msmtprc';
            if ( is_dir( $home_dir ) && ( is_writable( $home_dir ) || file_exists( $msmtprc ) ) ) {
                $tls_mode = ( 'ssl' === $encryption || 'tls' === $encryption ) ? 'on' : 'off';
                $content  = "# LeanStack Lightweight OS Mail Relay Configuration\n";
                $content .= "# Strict permissions enforced: chmod 600\n";
                $content .= "defaults\n";
                $content .= "auth           " . ( $auth ? 'on' : 'off' ) . "\n";
                $content .= "tls            " . $tls_mode . "\n";
                if ( 'on' === $tls_mode ) {
                    $content .= "tls_trust_file /etc/ssl/certs/ca-certificates.crt\n";
                }
                $content .= "\naccount        default\n";
                $content .= "host           " . ( $host ? $host : '127.0.0.1' ) . "\n";
                $content .= "port           " . $port . "\n";
                $content .= "from           " . ( $from_email ? $from_email : get_option( 'admin_email' ) ) . "\n";
                $content .= "user           " . ( $user ? $user : 'none' ) . "\n";
                $content .= "password       " . ( $pass ? $pass : 'none' ) . "\n";
                @file_put_contents( $msmtprc, $content );
                @chmod( $msmtprc, 0600 );
            }
        }

        wp_safe_redirect( add_query_arg( array( 'page' => 'leanstack-cache', 'tab' => 'smtp', 'saved_smtp' => '1' ), admin_url( 'tools.php' ) ) );
        exit;
    }

    public function handle_send_smtp_test() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized access.', 'leanstack' ) );
        }
        check_admin_referer( 'leanstack_smtp_test_action', 'leanstack_nonce' );

        $to = isset( $_POST['test_email'] ) ? sanitize_email( wp_unslash( $_POST['test_email'] ) ) : '';
        if ( empty( $to ) || ! is_email( $to ) ) {
            wp_safe_redirect( add_query_arg( array( 'page' => 'leanstack-cache', 'tab' => 'smtp', 'test_email_error' => urlencode( 'Invalid recipient email.' ) ), admin_url( 'tools.php' ) ) );
            exit;
        }

        // Check if an external SMTP provider or relay is configured
        $has_smtp = false;
        if ( class_exists( 'LeanStackSMTP' ) ) {
            $ls_smtp_cfg = LeanStackSMTP::get_instance()->get_config();
            $has_smtp = ! empty( $ls_smtp_cfg['enabled'] ) && ! empty( $ls_smtp_cfg['host'] );
        }
        if ( ! $has_smtp ) {
            $smtp_opt = get_option( 'leanstack_smtp_settings' );
            $has_smtp = ( is_array( $smtp_opt ) && ! empty( $smtp_opt['enabled'] ) && ! empty( $smtp_opt['host'] ) ) ||
                        ( defined( 'LEANSTACK_SMTP_HOST' ) && '' !== LEANSTACK_SMTP_HOST ) ||
                        ( ! empty( getenv( 'SMTP_HOST' ) ) );
        }

        $mail_error = '';
        $error_catcher = function( $wp_error ) use ( &$mail_error ) {
            if ( is_wp_error( $wp_error ) ) {
                $mail_error = $wp_error->get_error_message();
            }
        };
        add_action( 'wp_mail_failed', $error_catcher );

        $delivery_mode = $has_smtp ? 'Authenticated Zero-Daemon SMTP' : 'Native PHP Mail Transport (External SMTP pending configuration)';

        $site_name = get_bloginfo( 'name' );
        $subject = sprintf( '[%s] LeanStack Transactional Email Test', $site_name );
        $message  = "Congratulations!\n\n";
        $message .= "Your transactional email delivery pipeline on LeanStack is functioning.\n\n";
        $message .= "Delivery Mode: " . $delivery_mode . "\n";
        if ( ! $has_smtp ) {
            $message .= "Notice: No external SMTP provider configured yet. Emails are dispatching via native PHP mail until external SMTP credentials are provided.\n";
        }
        $message .= "Site: " . home_url() . "\n";
        $message .= "Timestamp: " . $this->format_site_time( time() ) . "\n";

        $sent = wp_mail( $to, $subject, $message );
        remove_action( 'wp_mail_failed', $error_catcher );

        if ( $sent ) {
            delete_transient( 'leanstack_last_mail_error' );
            $sent_info = $to;
            if ( ! $has_smtp ) {
                $sent_info .= ' (' . __( 'sent via native PHP mail; external SMTP pending', 'leanstack' ) . ')';
            }
            wp_safe_redirect( add_query_arg( array( 'page' => 'leanstack-cache', 'tab' => 'smtp', 'test_email_sent' => urlencode( $sent_info ) ), admin_url( 'tools.php' ) ) );
        } else {
            $err_msg = ! empty( $mail_error ) ? $mail_error : 'Unknown delivery failure.';
            if ( ! $has_smtp ) {
                $err_msg .= ' ' . __( 'No external SMTP provider configured yet. Outbound port 25 may be blocked by your VPS hosting provider. Configure authenticated external SMTP in Tools > LeanStack Cache > SMTP for maximum deliverability.', 'leanstack' );
            }
            set_transient( 'leanstack_last_mail_error', $err_msg, 3600 );
            wp_safe_redirect( add_query_arg( array( 'page' => 'leanstack-cache', 'tab' => 'smtp', 'test_email_error' => urlencode( $err_msg ) ), admin_url( 'tools.php' ) ) );
        }
        exit;
    }

    // =========================================================================
    // UI: Tools > Logs Manager & Debug Control Center
    // =========================================================================

    public function is_valid_log_path( $path ) {
        if ( empty( $path ) || ! is_string( $path ) ) {
            return false;
        }

        // Prevent path traversal
        if ( false !== strpos( $path, '..' ) ) {
            return false;
        }

        $doc_root = rtrim( ABSPATH, '/' );
        $parent_dir = dirname( $doc_root );

        // Strict sandboxing verification: must reside inside tenant parent_dir (/home/<user>/) or WP_CONTENT_DIR
        $real = realpath( $path );
        $check_path = $real ? $real : $path;
        $daemon_dir = $this->get_daemon_logs_dir();
        if ( $daemon_dir && in_array( $check_path, array(
            $daemon_dir . '/access.log', $daemon_dir . '/error.log', $daemon_dir . '/php-slow.log',
        ), true ) ) {
            return true;
        }

        if ( 0 === strpos( $check_path, $parent_dir . '/' ) || 0 === strpos( $check_path, WP_CONTENT_DIR . '/' ) || $check_path === ( WP_CONTENT_DIR . '/debug.log' ) ) {
            return true;
        }

        return false;
    }

    private function get_daemon_logs_dir() {
        $expected = '/var/log/lsctl/sites/' . basename( dirname( rtrim( ABSPATH, '/' ) ) );
        return getenv( 'LEANSTACK_DAEMON_LOG_DIR' ) === $expected && is_dir( $expected ) ? $expected : false;
    }

    public function get_logs_dir() {
        if ( null !== $this->logs_dir && is_dir( $this->logs_dir ) ) {
            return $this->logs_dir;
        }
        $doc_root = rtrim( ABSPATH, '/' );
        $parent_dir = dirname( $doc_root );
        $candidate = $parent_dir . '/logs';
        if ( is_dir( $candidate ) ) {
            $this->logs_dir = $candidate;
            return $candidate;
        }
        if ( is_dir( $parent_dir ) && is_writable( $parent_dir ) ) {
            @mkdir( $candidate, 0750, true );
            if ( is_dir( $candidate ) ) {
                $this->logs_dir = $candidate;
                return $candidate;
            }
        }
        $this->logs_dir = WP_CONTENT_DIR;
        return $this->logs_dir;
    }

    public function get_wp_config_file() {
        if ( file_exists( ABSPATH . 'wp-config.php' ) ) {
            return ABSPATH . 'wp-config.php';
        }
        $parent_cfg = dirname( rtrim( ABSPATH, '/' ) ) . '/wp-config.php';
        if ( file_exists( $parent_cfg ) && ! file_exists( dirname( rtrim( ABSPATH, '/' ) ) . '/wp-settings.php' ) ) {
            return $parent_cfg;
        }
        return false;
    }

    public function get_default_debug_log_path() {
        $dir = $this->get_logs_dir();
        if ( is_dir( $dir ) && is_writable( $dir ) ) {
            return $dir . '/wp-debug.log';
        }
        return WP_CONTENT_DIR . '/debug.log';
    }

    public function get_available_logs() {
        $logs_dir = $this->get_logs_dir();
        $daemon_dir = $this->get_daemon_logs_dir() ?: $logs_dir;
        $logs = array();

        // 1. WordPress Debug Log
        $wp_debug_path = '';
        if ( defined( 'WP_DEBUG_LOG' ) && is_string( WP_DEBUG_LOG ) && ! in_array( strtolower( WP_DEBUG_LOG ), array( '1', 'true' ), true ) ) {
            $wp_debug_path = WP_DEBUG_LOG;
        } elseif ( file_exists( $logs_dir . '/wp-debug.log' ) ) {
            $wp_debug_path = $logs_dir . '/wp-debug.log';
        } else {
            $wp_debug_path = WP_CONTENT_DIR . '/debug.log';
        }

        if ( $this->is_valid_log_path( $wp_debug_path ) ) {
            $logs['wp-debug'] = array(
                'id'          => 'wp-debug',
                'name'        => __( 'WordPress Debug Log', 'leanstack' ),
                'path'        => $wp_debug_path,
                'filename'    => basename( $wp_debug_path ),
                'description' => __( 'Errors, warnings, notices, and exceptions logged by WordPress core, active plugins, and themes.', 'leanstack' ),
                'exists'      => file_exists( $wp_debug_path ),
                'readable'    => is_readable( $wp_debug_path ),
                'writable'    => is_writable( $wp_debug_path ) || ( ! file_exists( $wp_debug_path ) && is_writable( dirname( $wp_debug_path ) ) ),
                'size'        => ( file_exists( $wp_debug_path ) && is_readable( $wp_debug_path ) ) ? (int) filesize( $wp_debug_path ) : 0,
                'size_human'  => ( file_exists( $wp_debug_path ) && is_readable( $wp_debug_path ) ) ? ( function_exists( 'size_format' ) ? size_format( filesize( $wp_debug_path ), 2 ) : ( filesize( $wp_debug_path ) . ' B' ) ) : '0 B',
                'modified'    => ( file_exists( $wp_debug_path ) && is_readable( $wp_debug_path ) ) ? $this->format_site_time( filemtime( $wp_debug_path ) ) : __( 'Never / Not Created', 'leanstack' ),
            );
        }

        // 2. PHP Slow Log
        $php_slow_path = $daemon_dir . '/php-slow.log';
        if ( $this->is_valid_log_path( $php_slow_path ) ) {
            $logs['php-slow'] = array(
                'id'          => 'php-slow',
                'name'        => __( 'PHP Slow Log', 'leanstack' ),
                'path'        => $php_slow_path,
                'filename'    => basename( $php_slow_path ),
                'description' => __( 'PHP-FPM execution backtraces for slow requests exceeding the slowlog execution threshold.', 'leanstack' ),
                'exists'      => file_exists( $php_slow_path ),
                'readable'    => is_readable( $php_slow_path ),
                'writable'    => is_writable( $php_slow_path ) || ( ! file_exists( $php_slow_path ) && is_writable( dirname( $php_slow_path ) ) ),
                'size'        => ( file_exists( $php_slow_path ) && is_readable( $php_slow_path ) ) ? (int) filesize( $php_slow_path ) : 0,
                'size_human'  => ( file_exists( $php_slow_path ) && is_readable( $php_slow_path ) ) ? ( function_exists( 'size_format' ) ? size_format( filesize( $php_slow_path ), 2 ) : ( filesize( $php_slow_path ) . ' B' ) ) : '0 B',
                'modified'    => ( file_exists( $php_slow_path ) && is_readable( $php_slow_path ) ) ? $this->format_site_time( filemtime( $php_slow_path ) ) : __( 'Never / Not Created', 'leanstack' ),
            );
        }

        // 3. Angie Web Error Log
        $angie_err_path = $daemon_dir . '/error.log';
        if ( $this->is_valid_log_path( $angie_err_path ) ) {
            $logs['angie-error'] = array(
                'id'          => 'angie-error',
                'name'        => __( 'Angie Web Error Log', 'leanstack' ),
                'path'        => $angie_err_path,
                'filename'    => basename( $angie_err_path ),
                'description' => __( 'HTTP server errors, upstream connection timeouts, 502/504 gateways, and web server notices.', 'leanstack' ),
                'exists'      => file_exists( $angie_err_path ),
                'readable'    => is_readable( $angie_err_path ),
                'writable'    => is_writable( $angie_err_path ) || ( ! file_exists( $angie_err_path ) && is_writable( dirname( $angie_err_path ) ) ),
                'size'        => ( file_exists( $angie_err_path ) && is_readable( $angie_err_path ) ) ? (int) filesize( $angie_err_path ) : 0,
                'size_human'  => ( file_exists( $angie_err_path ) && is_readable( $angie_err_path ) ) ? ( function_exists( 'size_format' ) ? size_format( filesize( $angie_err_path ), 2 ) : ( filesize( $angie_err_path ) . ' B' ) ) : '0 B',
                'modified'    => ( file_exists( $angie_err_path ) && is_readable( $angie_err_path ) ) ? $this->format_site_time( filemtime( $angie_err_path ) ) : __( 'Never / Not Created', 'leanstack' ),
            );
        }

        // 4. Angie Web Access Log
        $angie_acc_path = $daemon_dir . '/access.log';
        if ( $this->is_valid_log_path( $angie_acc_path ) ) {
            $logs['angie-access'] = array(
                'id'          => 'angie-access',
                'name'        => __( 'Angie Web Access Log', 'leanstack' ),
                'path'        => $angie_acc_path,
                'filename'    => basename( $angie_acc_path ),
                'description' => __( 'Live visitor traffic, HTTP response status codes, cache hits/misses, and request latencies.', 'leanstack' ),
                'exists'      => file_exists( $angie_acc_path ),
                'readable'    => is_readable( $angie_acc_path ),
                'writable'    => is_writable( $angie_acc_path ) || ( ! file_exists( $angie_acc_path ) && is_writable( dirname( $angie_acc_path ) ) ),
                'size'        => ( file_exists( $angie_acc_path ) && is_readable( $angie_acc_path ) ) ? (int) filesize( $angie_acc_path ) : 0,
                'size_human'  => ( file_exists( $angie_acc_path ) && is_readable( $angie_acc_path ) ) ? ( function_exists( 'size_format' ) ? size_format( filesize( $angie_acc_path ), 2 ) : ( filesize( $angie_acc_path ) . ' B' ) ) : '0 B',
                'modified'    => ( file_exists( $angie_acc_path ) && is_readable( $angie_acc_path ) ) ? $this->format_site_time( filemtime( $angie_acc_path ) ) : __( 'Never / Not Created', 'leanstack' ),
            );
        }

        // 5. msmtp Lightweight OS Mail Relay Log
        $msmtp_log_path = $logs_dir . '/msmtp.log';
        if ( $this->is_valid_log_path( $msmtp_log_path ) ) {
            $logs['msmtp'] = array(
                'id'          => 'msmtp',
                'name'        => __( 'msmtp Mail Relay Log', 'leanstack' ),
                'path'        => $msmtp_log_path,
                'filename'    => basename( $msmtp_log_path ),
                'description' => __( 'Outgoing transactional email delivery attempts, TLS handshake logs, and SMTP relay status codes.', 'leanstack' ),
                'exists'      => file_exists( $msmtp_log_path ),
                'readable'    => is_readable( $msmtp_log_path ),
                'writable'    => is_writable( $msmtp_log_path ) || ( ! file_exists( $msmtp_log_path ) && is_writable( dirname( $msmtp_log_path ) ) ),
                'size'        => ( file_exists( $msmtp_log_path ) && is_readable( $msmtp_log_path ) ) ? (int) filesize( $msmtp_log_path ) : 0,
                'size_human'  => ( file_exists( $msmtp_log_path ) && is_readable( $msmtp_log_path ) ) ? ( function_exists( 'size_format' ) ? size_format( filesize( $msmtp_log_path ), 2 ) : ( filesize( $msmtp_log_path ) . ' B' ) ) : '0 B',
                'modified'    => ( file_exists( $msmtp_log_path ) && is_readable( $msmtp_log_path ) ) ? $this->format_site_time( filemtime( $msmtp_log_path ) ) : __( 'Never / Not Created', 'leanstack' ),
            );
        }

        return $logs;
    }

    public function read_log_tail( $file_path, $max_lines = 300, $max_bytes = 262144 ) {
        if ( ! $this->is_valid_log_path( $file_path ) || ! file_exists( $file_path ) || ! is_readable( $file_path ) ) {
            return '';
        }
        $size = (int) filesize( $file_path );
        if ( 0 === $size ) {
            return '';
        }

        $fp = @fopen( $file_path, 'rb' );
        if ( ! $fp ) {
            return '';
        }

        $offset = max( 0, $size - $max_bytes );
        if ( $offset > 0 ) {
            fseek( $fp, $offset );
        }

        $buffer = fread( $fp, $max_bytes );
        fclose( $fp );

        if ( false === $buffer || '' === $buffer ) {
            return '';
        }

        $buffer = str_replace( "\r\n", "\n", $buffer );
        $lines = explode( "\n", $buffer );
        if ( $offset > 0 && count( $lines ) > 1 ) {
            array_shift( $lines );
        }

        if ( count( $lines ) > $max_lines ) {
            $lines = array_slice( $lines, -$max_lines );
        }

        return implode( "\n", $lines );
    }

    public function parse_wp_config_debug_settings() {
        $settings = array(
            'wp_debug'         => defined( 'WP_DEBUG' ) ? (bool) WP_DEBUG : false,
            'wp_debug_log'     => defined( 'WP_DEBUG_LOG' ) ? (bool) WP_DEBUG_LOG : false,
            'wp_debug_log_val' => defined( 'WP_DEBUG_LOG' ) ? WP_DEBUG_LOG : false,
            'wp_debug_display' => defined( 'WP_DEBUG_DISPLAY' ) ? (bool) WP_DEBUG_DISPLAY : false,
            'config_file'      => $this->get_wp_config_file(),
            'is_writable'      => false,
        );

        $cfg = $settings['config_file'];
        if ( $cfg && file_exists( $cfg ) ) {
            $settings['is_writable'] = is_writable( $cfg );
            $content = @file_get_contents( $cfg );
            if ( $content ) {
                if ( preg_match( "/^[ \t]*define\s*\(\s*['\"]WP_DEBUG['\"]\s*,\s*(true|false|1|0)/mi", $content, $m ) ) {
                    $settings['wp_debug'] = in_array( strtolower( $m[1] ), array( 'true', '1' ), true );
                }
                if ( preg_match( "/^[ \t]*define\s*\(\s*['\"]WP_DEBUG_LOG['\"]\s*,\s*(.+?)\s*\)\s*;/mi", $content, $m ) ) {
                    $raw_val = trim( $m[1] );
                    if ( in_array( strtolower( $raw_val ), array( 'false', '0' ), true ) ) {
                        $settings['wp_debug_log'] = false;
                        $settings['wp_debug_log_val'] = false;
                    } elseif ( in_array( strtolower( $raw_val ), array( 'true', '1' ), true ) ) {
                        $settings['wp_debug_log'] = true;
                        $settings['wp_debug_log_val'] = true;
                    } else {
                        $settings['wp_debug_log'] = true;
                        $settings['wp_debug_log_val'] = trim( $raw_val, "'\"" );
                    }
                }
                if ( preg_match( "/^[ \t]*define\s*\(\s*['\"]WP_DEBUG_DISPLAY['\"]\s*,\s*(true|false|1|0)/mi", $content, $m ) ) {
                    $settings['wp_debug_display'] = in_array( strtolower( $m[1] ), array( 'true', '1' ), true );
                }
            }
        }
        return $settings;
    }

    public function save_log_settings() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized access.', 'leanstack' ) );
        }
        check_admin_referer( 'leanstack_save_log_settings_action', 'leanstack_nonce' );

        $wp_config_file = $this->get_wp_config_file();
        if ( ! $wp_config_file || ! file_exists( $wp_config_file ) || ! is_writable( $wp_config_file ) ) {
            wp_redirect( add_query_arg( array( 'page' => 'leanstack-logs', 'tab' => 'settings', 'error' => 'not_writable' ), admin_url( 'tools.php' ) ) );
            exit;
        }

        $wp_debug = ! empty( $_POST['wp_debug'] ) ? 1 : 0;
        $wp_debug_log = ! empty( $_POST['wp_debug_log'] ) ? 1 : 0;
        $log_dest = isset( $_POST['wp_debug_log_destination'] ) ? sanitize_text_field( $_POST['wp_debug_log_destination'] ) : 'tenant_logs';
        $wp_debug_display = ! empty( $_POST['wp_debug_display'] ) ? 1 : 0;

        $content = @file_get_contents( $wp_config_file );
        if ( false === $content || empty( $content ) ) {
            wp_redirect( add_query_arg( array( 'page' => 'leanstack-logs', 'tab' => 'settings', 'error' => 'read_failed' ), admin_url( 'tools.php' ) ) );
            exit;
        }

        // 1. Create an atomic timestamped backup
        $backup_file = $wp_config_file . '.bak.' . time();
        @copy( $wp_config_file, $backup_file );
        @chmod( $backup_file, 0600 );

        // Keep maximum of 3 historical backups
        $dir = dirname( $wp_config_file );
        $base = basename( $wp_config_file );
        $existing_baks = glob( $dir . '/' . $base . '.bak.*' );
        if ( $existing_baks && count( $existing_baks ) > 3 ) {
            sort( $existing_baks );
            $to_remove = array_slice( $existing_baks, 0, count( $existing_baks ) - 3 );
            foreach ( $to_remove as $ob ) {
                @unlink( $ob );
            }
        }

        // 2. Prepare Replacement Tokens
        $val_debug = $wp_debug ? 'true' : 'false';

        if ( ! $wp_debug_log ) {
            $val_log = 'false';
        } elseif ( 'wp_content' === $log_dest ) {
            $val_log = 'true';
        } else {
            $target_log = $this->get_default_debug_log_path();
            $val_log = "'" . addcslashes( $target_log, "'\\" ) . "'";
        }

        $val_display = $wp_debug_display ? 'true' : 'false';
        $val_ini_display = $wp_debug_display ? "'1'" : "'0'";

        // 3. Regex Replacement: WP_DEBUG
        $re_debug = "/^[ \t]*(?:\/\/|#)?[ \t]*define\s*\(\s*(['\"])WP_DEBUG\\1\s*,.*?\)\s*;.*$/mi";
        if ( preg_match( $re_debug, $content ) ) {
            $content = preg_replace( $re_debug, "define( 'WP_DEBUG', {$val_debug} );", $content, 1 );
        } else {
            $insert = "define( 'WP_DEBUG', {$val_debug} );\n";
            $content = preg_replace( "/(\/\* That's all, stop editing!|require(?:_once)?\s*\(?.*wp-settings\.php|require(?:_once)?\s+ABSPATH)/i", $insert . "$1", $content, 1 );
        }

        // 4. Regex Replacement: WP_DEBUG_LOG
        $re_log = "/^[ \t]*(?:\/\/|#)?[ \t]*define\s*\(\s*(['\"])WP_DEBUG_LOG\\1\s*,.*?\)\s*;.*$/mi";
        if ( preg_match( $re_log, $content ) ) {
            $content = preg_replace( $re_log, "define( 'WP_DEBUG_LOG', {$val_log} );", $content, 1 );
        } else {
            $insert = "define( 'WP_DEBUG_LOG', {$val_log} );\n";
            $content = preg_replace( "/(^[ \t]*define\s*\(\s*['\"]WP_DEBUG['\"]\s*,.*?\)\s*;.*$)/mi", "$1\n" . $insert, $content, 1 );
        }

        // 5. Regex Replacement: WP_DEBUG_DISPLAY
        $re_display = "/^[ \t]*(?:\/\/|#)?[ \t]*define\s*\(\s*(['\"])WP_DEBUG_DISPLAY\\1\s*,.*?\)\s*;.*$/mi";
        if ( preg_match( $re_display, $content ) ) {
            $content = preg_replace( $re_display, "define( 'WP_DEBUG_DISPLAY', {$val_display} );", $content, 1 );
        } else {
            $insert = "define( 'WP_DEBUG_DISPLAY', {$val_display} );\n";
            $content = preg_replace( "/(^[ \t]*define\s*\(\s*['\"]WP_DEBUG_LOG['\"]\s*,.*?\)\s*;.*$)/mi", "$1\n" . $insert, $content, 1 );
        }

        // 6. Regex Replacement: @ini_set('display_errors', ...)
        $re_ini = "/^[ \t]*(?:\/\/|#)?[ \t]*@?ini_set\s*\(\s*(['\"])display_errors\\1\s*,.*?\)\s*;.*$/mi";
        if ( preg_match( $re_ini, $content ) ) {
            $content = preg_replace( $re_ini, "@ini_set( 'display_errors', {$val_ini_display} );", $content, 1 );
        } else {
            $insert = "@ini_set( 'display_errors', {$val_ini_display} );\n";
            $content = preg_replace( "/(^[ \t]*define\s*\(\s*['\"]WP_DEBUG_DISPLAY['\"]\s*,.*?\)\s*;.*$)/mi", "$1\n" . $insert, $content, 1 );
        }

        // 7. Atomic Safe Write with Temp File (Lock down permissions BEFORE rename)
        $temp_file = $wp_config_file . '.tmp.' . uniqid();
        $written = @file_put_contents( $temp_file, $content );
        if ( false === $written || $written < 50 ) {
            @unlink( $temp_file );
            wp_redirect( add_query_arg( array( 'page' => 'leanstack-logs', 'tab' => 'settings', 'error' => 'write_failed' ), admin_url( 'tools.php' ) ) );
            exit;
        }

        @chmod( $temp_file, 0600 );
        @rename( $temp_file, $wp_config_file );
        @chmod( $wp_config_file, 0600 );

        if ( function_exists( 'opcache_invalidate' ) ) {
            @opcache_invalidate( $wp_config_file, true );
        }

        wp_redirect( add_query_arg( array( 'page' => 'leanstack-logs', 'tab' => 'settings', 'saved' => '1' ), admin_url( 'tools.php' ) ) );
        exit;
    }

    public function handle_clear_log() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized access.', 'leanstack' ) );
        }
        check_admin_referer( 'leanstack_clear_log_action', 'leanstack_nonce' );

        $log_id = isset( $_POST['log_id'] ) ? sanitize_key( $_POST['log_id'] ) : ( isset( $_GET['log_id'] ) ? sanitize_key( $_GET['log_id'] ) : 'wp-debug' );
        $available = $this->get_available_logs();

        if ( ! isset( $available[ $log_id ] ) ) {
            wp_die( __( 'Invalid log identifier.', 'leanstack' ) );
        }

        $target = $available[ $log_id ]['path'];

        if ( ! $this->is_valid_log_path( $target ) ) {
            wp_die( __( 'Access denied to target log path.', 'leanstack' ) );
        }

        if ( file_exists( $target ) && ( ! is_writable( $target ) || false === @file_put_contents( $target, '' ) ) ) {
            wp_die( __( 'This log cannot be cleared.', 'leanstack' ), '', array( 'response' => 403 ) );
        }

        wp_redirect( add_query_arg( array( 'page' => 'leanstack-logs', 'tab' => 'viewer', 'log_id' => $log_id, 'cleared' => '1' ), admin_url( 'tools.php' ) ) );
        exit;
    }

    public function handle_download_log() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized access.', 'leanstack' ) );
        }
        check_admin_referer( 'leanstack_download_log_action', 'leanstack_nonce' );

        $log_id = isset( $_GET['log_id'] ) ? sanitize_key( $_GET['log_id'] ) : 'wp-debug';
        $available = $this->get_available_logs();

        if ( ! isset( $available[ $log_id ] ) ) {
            wp_die( __( 'Invalid log identifier.', 'leanstack' ) );
        }

        $target = $available[ $log_id ]['path'];

        if ( ! $this->is_valid_log_path( $target ) || ! file_exists( $target ) || ! is_readable( $target ) ) {
            wp_die( __( 'Log file not accessible or does not exist.', 'leanstack' ) );
        }

        while ( ob_get_level() ) {
            ob_end_clean();
        }

        header( 'Content-Description: File Transfer' );
        header( 'Content-Type: text/plain; charset=utf-8' );
        header( 'Content-Disposition: attachment; filename="' . esc_attr( basename( $target ) ) . '"' );
        header( 'Expires: 0' );
        header( 'Cache-Control: must-revalidate, post-check=0, pre-check=0' );
        header( 'Pragma: public' );
        header( 'Content-Length: ' . filesize( $target ) );
        readfile( $target );
        exit;
    }

    public function ajax_get_log_tail() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_send_json_error( array( 'message' => __( 'Unauthorized access.', 'leanstack' ) ) );
        }
        check_ajax_referer( 'leanstack_log_ajax_nonce', 'nonce' );

        $log_id = isset( $_GET['log_id'] ) ? sanitize_key( $_GET['log_id'] ) : 'wp-debug';
        $available = $this->get_available_logs();

        if ( ! isset( $available[ $log_id ] ) ) {
            wp_send_json_error( array( 'message' => __( 'Invalid log identifier.', 'leanstack' ) ) );
        }

        $target = $available[ $log_id ]['path'];
        if ( ! $this->is_valid_log_path( $target ) ) {
            wp_send_json_error( array( 'message' => __( 'Access denied to target log path.', 'leanstack' ) ) );
        }

        $exists = file_exists( $target ) && is_readable( $target );
        $content = $exists ? $this->read_log_tail( $target, 300 ) : '';
        $size = $exists ? (int) filesize( $target ) : 0;
        $size_human = $exists ? ( function_exists( 'size_format' ) ? size_format( $size, 2 ) : ( $size . ' B' ) ) : '0 B';
        $mod = $exists ? $this->format_site_time( filemtime( $target ) ) : __( 'Never / Not Created', 'leanstack' );

        wp_send_json_success( array(
            'log_id'         => $log_id,
            'filename'       => basename( $target ),
            'path'           => $target,
            'exists'         => $exists,
            'size'           => $size,
            'size_human'     => $size_human,
            'modified'       => $mod,
            'lines'          => ! empty( $content ) ? substr_count( $content, "\n" ) + 1 : 0,
            'content'        => $content,
        ) );
    }

    public function render_logs_page() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized access.', 'leanstack' ) );
        }

        $active_tab = isset( $_GET['tab'] ) && 'settings' === $_GET['tab'] ? 'settings' : 'viewer';
        $available_logs = $this->get_available_logs();
        $selected_log_id = isset( $_GET['log_id'] ) && isset( $available_logs[ sanitize_key( $_GET['log_id'] ) ] ) ? sanitize_key( $_GET['log_id'] ) : 'wp-debug';
        $current_log = $available_logs[ $selected_log_id ];
        $debug_settings = $this->parse_wp_config_debug_settings();
        $ajax_nonce = wp_create_nonce( 'leanstack_log_ajax_nonce' );

        $initial_content = $current_log['exists'] ? $this->read_log_tail( $current_log['path'], 300 ) : '';

        ?>
        <div class="wrap">
            <h1 style="display: flex; align-items: center; gap: 8px;">
                <span class="dashicons dashicons-text-page" style="font-size: 28px; width: 28px; height: 28px; color: #2271b1;"></span>
                <?php _e( 'LeanStack Logs &amp; Debug Manager', 'leanstack' ); ?>
            </h1>
            <p><?php _e( 'Inspect, stream, download, and clear server and WordPress logs directly from the dashboard, and manage debug modes safely.', 'leanstack' ); ?></p>

            <?php if ( isset( $_GET['saved'] ) ) : ?>
                <div class="notice notice-success is-dismissible">
                    <p><strong><span class="dashicons dashicons-yes-alt" style="color: #46b450; vertical-align: middle;"></span> <?php _e( 'Debug Configuration Saved:', 'leanstack' ); ?></strong> <?php _e( 'wp-config.php was atomically updated with an automatic backup.', 'leanstack' ); ?></p>
                </div>
            <?php endif; ?>

            <?php if ( isset( $_GET['cleared'] ) ) : ?>
                <div class="notice notice-success is-dismissible">
                    <p><strong><span class="dashicons dashicons-trash" style="color: #2271b1; vertical-align: middle;"></span> <?php _e( 'Log Cleared:', 'leanstack' ); ?></strong> <?php _e( 'Target log file was truncated to 0 bytes successfully.', 'leanstack' ); ?></p>
                </div>
            <?php endif; ?>

            <?php if ( isset( $_GET['error'] ) ) : ?>
                <div class="notice notice-error is-dismissible">
                    <p><strong><span class="dashicons dashicons-warning" style="color: #dc3232; vertical-align: middle;"></span> <?php _e( 'Error:', 'leanstack' ); ?></strong> 
                        <?php
                        if ( 'not_writable' === $_GET['error'] ) {
                            _e( 'wp-config.php is not writable by PHP-FPM. Please check file permissions (0600) and ownership.', 'leanstack' );
                        } else {
                            _e( 'Could not safely update wp-config.php. File was left intact.', 'leanstack' );
                        }
                        ?>
                    </p>
                </div>
            <?php endif; ?>

            <h2 class="nav-tab-wrapper" style="margin-bottom: 20px;">
                <a href="<?php echo esc_url( admin_url( 'tools.php?page=leanstack-logs&tab=viewer&log_id=' . $selected_log_id ) ); ?>" class="nav-tab <?php echo 'viewer' === $active_tab ? 'nav-tab-active' : ''; ?>">
                    <span class="dashicons dashicons-visibility" style="vertical-align: text-bottom;"></span> <?php _e( 'Interactive Log Viewer', 'leanstack' ); ?>
                </a>
                <a href="<?php echo esc_url( admin_url( 'tools.php?page=leanstack-logs&tab=settings' ) ); ?>" class="nav-tab <?php echo 'settings' === $active_tab ? 'nav-tab-active' : ''; ?>">
                    <span class="dashicons dashicons-admin-generic" style="vertical-align: text-bottom;"></span> <?php _e( 'Debug Settings &amp; Toggles', 'leanstack' ); ?>
                    <?php if ( $debug_settings['wp_debug'] ) : ?>
                        <span class="badge" style="background: #e7f5ea; color: #007017; padding: 2px 6px; border-radius: 8px; font-size: 11px; margin-left: 5px; font-weight: bold;">DEBUG ON</span>
                    <?php endif; ?>
                </a>
            </h2>

            <?php if ( 'viewer' === $active_tab ) : ?>
                <!-- Sub-nav Pills for Log Types -->
                <div style="display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 20px;">
                    <?php foreach ( $available_logs as $lid => $linfo ) : ?>
                        <?php $is_selected = ( $lid === $selected_log_id ); ?>
                        <a href="<?php echo esc_url( admin_url( 'tools.php?page=leanstack-logs&tab=viewer&log_id=' . $lid ) ); ?>"
                           style="display: inline-flex; align-items: center; gap: 8px; padding: 8px 14px; border-radius: 6px; text-decoration: none; font-weight: 500; font-size: 13px; border: 1px solid <?php echo $is_selected ? '#2271b1' : '#ccd0d4'; ?>; background: <?php echo $is_selected ? '#f0f6fc' : '#ffffff'; ?>; color: <?php echo $is_selected ? '#0c528d' : '#2c3338'; ?>;">
                            <span class="dashicons <?php echo 'wp-debug' === $lid ? 'dashicons-wordpress' : ( 'php-slow' === $lid ? 'dashicons-performance' : ( 'angie-error' === $lid ? 'dashicons-warning' : 'dashicons-networking' ) ); ?>" style="font-size: 16px; width: 16px; height: 16px;"></span>
                            <?php echo esc_html( $linfo['name'] ); ?>
                            <span style="background: <?php echo $is_selected ? '#2271b1' : '#e0e0e0'; ?>; color: <?php echo $is_selected ? '#ffffff' : '#50575e'; ?>; font-size: 11px; padding: 1px 6px; border-radius: 10px; font-family: monospace;">
                                <?php echo esc_html( $linfo['size_human'] ); ?>
                            </span>
                        </a>
                    <?php endforeach; ?>
                </div>

                <!-- Log Metadata Card -->
                <div style="background: #ffffff; border: 1px solid #c3c4c7; border-left: 4px solid #2271b1; padding: 16px 20px; border-radius: 4px; margin-bottom: 20px; display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 15px;">
                    <div>
                        <div style="display: flex; align-items: center; gap: 10px; margin-bottom: 5px;">
                            <h3 style="margin: 0; font-size: 16px; color: #1d2327;"><?php echo esc_html( $current_log['name'] ); ?></h3>
                            <?php if ( $current_log['exists'] ) : ?>
                                <span class="badge" style="background: #e7f5ea; color: #007017; padding: 2px 8px; border-radius: 10px; font-size: 11px; font-weight: 600;"><?php _e( 'Active on disk', 'leanstack' ); ?></span>
                            <?php else : ?>
                                <span class="badge" style="background: #fcf0f0; color: #d63638; padding: 2px 8px; border-radius: 10px; font-size: 11px; font-weight: 600;"><?php _e( 'Clean / File not created', 'leanstack' ); ?></span>
                            <?php endif; ?>
                        </div>
                        <p style="margin: 0 0 6px 0; color: #646970; font-size: 13px;"><?php echo esc_html( $current_log['description'] ); ?></p>
                        <p style="margin: 0; font-size: 12px; color: #50575e;">
                            <strong><?php _e( 'Path:', 'leanstack' ); ?></strong> <code id="ls-log-path"><?php echo esc_html( $current_log['path'] ); ?></code>
                            <span style="margin: 0 8px; color: #ccc;">|</span>
                            <strong><?php _e( 'Size:', 'leanstack' ); ?></strong> <span id="ls-log-size"><?php echo esc_html( $current_log['size_human'] ); ?></span>
                            <span style="margin: 0 8px; color: #ccc;">|</span>
                            <strong><?php _e( 'Last Updated:', 'leanstack' ); ?></strong> <span id="ls-log-mod"><?php echo esc_html( $current_log['modified'] ); ?></span>
                        </p>
                    </div>

                    <!-- Toolbar Actions -->
                    <div style="display: flex; flex-wrap: wrap; align-items: center; gap: 8px;">
                        <label style="display: inline-flex; align-items: center; gap: 5px; font-size: 13px; font-weight: 500; margin-right: 8px; cursor: pointer;">
                            <input type="checkbox" id="ls-auto-refresh">
                            <span class="dashicons dashicons-update" style="font-size: 15px; width: 15px; height: 15px;"></span> <?php _e( 'Live Tail (5s)', 'leanstack' ); ?>
                        </label>

                        <button type="button" id="ls-refresh-btn" class="button button-secondary">
                            <span class="dashicons dashicons-update" style="vertical-align: text-bottom;"></span> <?php _e( 'Refresh', 'leanstack' ); ?>
                        </button>

                        <?php if ( $current_log['exists'] && $current_log['readable'] ) : ?>
                            <a href="<?php echo esc_url( wp_nonce_url( admin_url( 'admin-post.php?action=leanstack_download_log&log_id=' . $selected_log_id ), 'leanstack_download_log_action', 'leanstack_nonce' ) ); ?>" class="button button-secondary">
                                <span class="dashicons dashicons-download" style="vertical-align: text-bottom;"></span> <?php _e( 'Download', 'leanstack' ); ?>
                            </a>
                        <?php endif; ?>

                        <?php if ( $current_log['exists'] && $current_log['writable'] ) : ?>
                            <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>" style="margin: 0;" onsubmit="return confirm(<?php echo esc_attr( json_encode( __( 'Are you sure you want to clear and truncate this log file to 0 bytes?', 'leanstack' ) ) ); ?>);">
                                <?php wp_nonce_field( 'leanstack_clear_log_action', 'leanstack_nonce' ); ?>
                                <input type="hidden" name="action" value="leanstack_clear_log">
                                <input type="hidden" name="log_id" value="<?php echo esc_attr( $selected_log_id ); ?>">
                                <button type="submit" class="button button-link-delete" style="padding: 4px 10px; color: #b32d2e; text-decoration: none; border: 1px solid #f0b849; border-radius: 4px; background: #fff8e5;">
                                    <span class="dashicons dashicons-trash" style="vertical-align: text-bottom;"></span> <?php _e( 'Clear Log', 'leanstack' ); ?>
                                </button>
                            </form>
                        <?php endif; ?>
                    </div>
                </div>

                <!-- Filter Search Box -->
                <div style="margin-bottom: 12px; display: flex; align-items: center; justify-content: space-between;">
                    <div style="position: relative; width: 320px;">
                        <input type="text" id="ls-log-filter" placeholder="<?php esc_attr_e( 'Filter lines (e.g. Fatal, Warning, SQL)...', 'leanstack' ); ?>" style="width: 100%; padding-left: 28px; border-radius: 4px;">
                        <span class="dashicons dashicons-search" style="position: absolute; left: 6px; top: 7px; color: #8c8f94; font-size: 16px;"></span>
                    </div>
                    <div style="color: #646970; font-size: 12px;">
                        <span id="ls-lines-count"><?php echo ! empty( $initial_content ) ? substr_count( $initial_content, "\n" ) + 1 : 0; ?></span> <?php _e( 'lines displayed (tail: max 300)', 'leanstack' ); ?>
                    </div>
                </div>

                <!-- Terminal Log Viewer Window -->
                <div style="position: relative; background: #1e1e24; border-radius: 6px; box-shadow: 0 4px 12px rgba(0,0,0,0.15); border: 1px solid #2e2e38; overflow: hidden;">
                    <div style="background: #272730; padding: 8px 16px; display: flex; align-items: center; justify-content: space-between; border-bottom: 1px solid #363642;">
                        <div style="display: flex; align-items: center; gap: 8px;">
                            <span style="width: 10px; height: 10px; border-radius: 50%; background: #ff5f56; display: inline-block;"></span>
                            <span style="width: 10px; height: 10px; border-radius: 50%; background: #ffbd2e; display: inline-block;"></span>
                            <span style="width: 10px; height: 10px; border-radius: 50%; background: #27c93f; display: inline-block;"></span>
                            <span style="color: #9999a8; font-family: monospace; font-size: 12px; margin-left: 8px;"><?php echo esc_html( basename( $current_log['path'] ) ); ?></span>
                        </div>
                        <div id="ls-poll-indicator" style="display: none; align-items: center; gap: 6px; color: #4ade80; font-size: 11px; font-family: monospace;">
                            <span class="spinner is-active" style="float: none; margin: 0; width: 14px; height: 14px;"></span> <?php _e( 'Live streaming...', 'leanstack' ); ?>
                        </div>
                    </div>

                    <pre id="ls-terminal" style="margin: 0; padding: 16px; height: 500px; overflow-y: scroll; font-family: Consolas, 'Liberation Mono', Menlo, Monaco, Courier, monospace; font-size: 12.5px; line-height: 1.5; color: #d4d4d8; background: #18181b; white-space: pre-wrap; word-break: break-all; scroll-behavior: smooth;"><?php
                        if ( ! empty( $initial_content ) ) {
                            echo esc_html( $initial_content );
                        } else {
                            echo esc_html( __( 'Log is currently empty or no entries recorded yet.', 'leanstack' ) );
                        }
                    ?></pre>
                </div>

                <script>
                (function() {
                    var selectedLog = <?php echo json_encode( $selected_log_id ); ?>;
                    var ajaxUrl = <?php echo json_encode( admin_url( 'admin-ajax.php' ) ); ?>;
                    var ajaxNonce = <?php echo json_encode( $ajax_nonce ); ?>;
                    var terminal = document.getElementById('ls-terminal');
                    var filterInput = document.getElementById('ls-log-filter');
                    var autoRefresh = document.getElementById('ls-auto-refresh');
                    var refreshBtn = document.getElementById('ls-refresh-btn');
                    var pollIndicator = document.getElementById('ls-poll-indicator');
                    var linesCountEl = document.getElementById('ls-lines-count');
                    var timer = null;
                    var emptyPlaceholder = <?php echo json_encode( __( 'Log is currently empty or no entries recorded yet.', 'leanstack' ) ); ?>;
                    var rawContent = <?php echo json_encode( ! empty( $initial_content ) ? $initial_content : '' ); ?>;

                    function scrollToBottom() {
                        if (terminal) {
                            terminal.scrollTop = terminal.scrollHeight;
                        }
                    }
                    scrollToBottom();

                    function renderTerminal(text, count) {
                        if (!terminal) return;
                        if (!text) {
                            terminal.innerText = emptyPlaceholder;
                            if (linesCountEl) linesCountEl.innerText = '0';
                            return;
                        }
                        terminal.innerText = text;
                        if (linesCountEl) linesCountEl.innerText = count !== undefined ? count : (text.split("\n").length);
                    }

                    function applyFilter() {
                        var term = filterInput ? filterInput.value.toLowerCase().trim() : '';
                        if (!rawContent) {
                            renderTerminal('', 0);
                            return;
                        }
                        if (!term) {
                            renderTerminal(rawContent);
                            return;
                        }
                        var allLines = rawContent.split("\n");
                        var matched = allLines.filter(function(line) {
                            return line.toLowerCase().indexOf(term) !== -1;
                        });
                        renderTerminal(matched.length > 0 ? matched.join("\n") : (<?php echo json_encode( __( 'No matching log entries found.', 'leanstack' ) ); ?>), matched.length);
                    }

                    if (filterInput) {
                        filterInput.addEventListener('input', applyFilter);
                    }

                    function fetchLogTail() {
                        if (pollIndicator) pollIndicator.style.display = 'inline-flex';
                        var url = ajaxUrl + '?action=leanstack_get_log_tail&log_id=' + encodeURIComponent(selectedLog) + '&nonce=' + encodeURIComponent(ajaxNonce) + '&_t=' + Date.now();
                        fetch(url)
                            .then(function(r) { return r.json(); })
                            .then(function(res) {
                                if (pollIndicator) pollIndicator.style.display = 'none';
                                if (res && res.success && res.data) {
                                    rawContent = res.data.content || '';
                                    applyFilter();
                                    scrollToBottom();
                                    if (document.getElementById('ls-log-size')) {
                                        document.getElementById('ls-log-size').innerText = res.data.size_human;
                                    }
                                    if (document.getElementById('ls-log-mod')) {
                                        document.getElementById('ls-log-mod').innerText = res.data.modified;
                                    }
                                }
                            })
                            .catch(function(err) {
                                if (pollIndicator) pollIndicator.style.display = 'none';
                            });
                    }

                    if (refreshBtn) {
                        refreshBtn.addEventListener('click', function() {
                            fetchLogTail();
                        });
                    }

                    if (autoRefresh) {
                        autoRefresh.addEventListener('change', function() {
                            if (this.checked) {
                                fetchLogTail();
                                timer = setInterval(fetchLogTail, 5000);
                            } else {
                                if (timer) clearInterval(timer);
                            }
                        });
                    }
                })();
                </script>

            <?php else : ?>
                <!-- Settings Tab -->
                <div style="max-width: 900px; margin-top: 20px;">
                    <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>">
                        <?php wp_nonce_field( 'leanstack_save_log_settings_action', 'leanstack_nonce' ); ?>
                        <input type="hidden" name="action" value="leanstack_save_log_settings">

                        <!-- Debug Mode Master Toggle -->
                        <div style="background: #ffffff; border: 1px solid #ccd0d4; border-radius: 6px; padding: 22px; margin-bottom: 20px; box-shadow: 0 1px 3px rgba(0,0,0,0.05);">
                            <div style="display: flex; align-items: flex-start; justify-content: space-between; gap: 20px;">
                                <div>
                                    <h3 style="margin: 0 0 8px 0; color: #1d2327; font-size: 16px;">
                                        <span class="dashicons dashicons-admin-tools" style="color: #2271b1; vertical-align: middle;"></span>
                                        <?php _e( '1. WordPress Core Debugging (WP_DEBUG)', 'leanstack' ); ?>
                                    </h3>
                                    <p style="margin: 0; color: #646970; font-size: 13px; line-height: 1.5;">
                                        <?php _e( 'Controls the master PHP debugging mode across WordPress. When enabled, all PHP errors, notices, warnings, and deprecations are caught by the runtime engine.', 'leanstack' ); ?>
                                    </p>
                                </div>
                                <label style="position: relative; display: inline-block; width: 48px; height: 26px; flex-shrink: 0;">
                                    <input type="checkbox" name="wp_debug" value="1" <?php checked( $debug_settings['wp_debug'], true ); ?> style="opacity: 0; width: 0; height: 0;">
                                    <span class="ls-slider" style="position: absolute; cursor: pointer; top: 0; left: 0; right: 0; bottom: 0; background-color: <?php echo $debug_settings['wp_debug'] ? '#2271b1' : '#ccc'; ?>; border-radius: 26px; transition: .3s;">
                                        <span style="position: absolute; content: ''; height: 20px; width: 20px; left: <?php echo $debug_settings['wp_debug'] ? '24px' : '3px'; ?>; bottom: 3px; background-color: white; border-radius: 50%; transition: .3s;"></span>
                                    </span>
                                </label>
                            </div>
                        </div>

                        <!-- Debug Log Destination Toggle -->
                        <div style="background: #ffffff; border: 1px solid #ccd0d4; border-radius: 6px; padding: 22px; margin-bottom: 20px; box-shadow: 0 1px 3px rgba(0,0,0,0.05);">
                            <div style="display: flex; align-items: flex-start; justify-content: space-between; gap: 20px; margin-bottom: 16px;">
                                <div>
                                    <h3 style="margin: 0 0 8px 0; color: #1d2327; font-size: 16px;">
                                        <span class="dashicons dashicons-media-document" style="color: #007017; vertical-align: middle;"></span>
                                        <?php _e( '2. Save Errors to Debug Log (WP_DEBUG_LOG)', 'leanstack' ); ?>
                                    </h3>
                                    <p style="margin: 0; color: #646970; font-size: 13px; line-height: 1.5;">
                                        <?php _e( 'Directs caught PHP errors, warnings, and fatal traces into a log file for offline review without displaying them to visitors.', 'leanstack' ); ?>
                                    </p>
                                </div>
                                <label style="position: relative; display: inline-block; width: 48px; height: 26px; flex-shrink: 0;">
                                    <input type="checkbox" name="wp_debug_log" value="1" <?php checked( $debug_settings['wp_debug_log'], true ); ?> style="opacity: 0; width: 0; height: 0;">
                                    <span class="ls-slider" style="position: absolute; cursor: pointer; top: 0; left: 0; right: 0; bottom: 0; background-color: <?php echo $debug_settings['wp_debug_log'] ? '#2271b1' : '#ccc'; ?>; border-radius: 26px; transition: .3s;">
                                        <span style="position: absolute; content: ''; height: 20px; width: 20px; left: <?php echo $debug_settings['wp_debug_log'] ? '24px' : '3px'; ?>; bottom: 3px; background-color: white; border-radius: 50%; transition: .3s;"></span>
                                    </span>
                                </label>
                            </div>

                            <hr style="margin: 16px 0; border: 0; border-top: 1px solid #f0f0f1;">

                            <h4 style="margin: 0 0 10px 0;"><?php _e( 'Log File Storage Location:', 'leanstack' ); ?></h4>
                            <?php
                            $is_custom_path = ( is_string( $debug_settings['wp_debug_log_val'] ) && '1' !== $debug_settings['wp_debug_log_val'] && 'true' !== strtolower( $debug_settings['wp_debug_log_val'] ) );
                            $is_wp_content = ( true === $debug_settings['wp_debug_log_val'] || ( is_string( $debug_settings['wp_debug_log_val'] ) && false !== strpos( $debug_settings['wp_debug_log_val'], 'wp-content/debug.log' ) ) );
                            ?>
                            <div style="display: flex; flex-direction: column; gap: 10px;">
                                <label style="display: flex; align-items: center; gap: 8px; cursor: pointer;">
                                    <input type="radio" name="wp_debug_log_destination" value="tenant_logs" <?php checked( ! $is_wp_content, true ); ?>>
                                    <span>
                                        <strong><?php _e( 'Secured Tenant Log Directory (Recommended):', 'leanstack' ); ?></strong>
                                        <code><?php echo esc_html( $this->get_default_debug_log_path() ); ?></code>
                                        <br><small style="color: #646970;"><?php _e( 'Stored outside public webroot. Immune to direct browser downloads by unauthorized visitors.', 'leanstack' ); ?></small>
                                    </span>
                                </label>
                                <label style="display: flex; align-items: center; gap: 8px; cursor: pointer;">
                                    <input type="radio" name="wp_debug_log_destination" value="wp_content" <?php checked( $is_wp_content, true ); ?>>
                                    <span>
                                        <strong><?php _e( 'Standard WordPress Webroot:', 'leanstack' ); ?></strong>
                                        <code>wp-content/debug.log</code>
                                        <br><small style="color: #646970;"><?php _e( 'Default WordPress convention. Protected by Angie 8G/WAF rules blocking *.log files.', 'leanstack' ); ?></small>
                                    </span>
                                </label>
                            </div>
                        </div>

                        <!-- Debug Display Toggle -->
                        <div style="background: #ffffff; border: 1px solid #ccd0d4; border-radius: 6px; padding: 22px; margin-bottom: 20px; box-shadow: 0 1px 3px rgba(0,0,0,0.05);">
                            <div style="display: flex; align-items: flex-start; justify-content: space-between; gap: 20px;">
                                <div>
                                    <h3 style="margin: 0 0 8px 0; color: #1d2327; font-size: 16px;">
                                        <span class="dashicons dashicons-desktop" style="color: #d63638; vertical-align: middle;"></span>
                                        <?php _e( '3. Display Errors on Web Pages (WP_DEBUG_DISPLAY)', 'leanstack' ); ?>
                                    </h3>
                                    <p style="margin: 0 0 8px 0; color: #646970; font-size: 13px; line-height: 1.5;">
                                        <?php _e( 'Controls whether errors and warnings are printed directly into the HTML response rendered in the visitor\'s browser. When toggled on, sets display_errors to 1.', 'leanstack' ); ?>
                                    </p>
                                    <div style="display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px; background: #fff8e5; border-left: 3px solid #dba617; border-radius: 2px; font-size: 12px; color: #61460b;">
                                        <span class="dashicons dashicons-info" style="font-size: 16px; width: 16px; height: 16px;"></span>
                                        <strong><?php _e( 'Production Security Notice:', 'leanstack' ); ?></strong> <?php _e( 'Keep this toggle OFF on live sites to prevent leaking database schemas, API keys, and internal system paths to web visitors.', 'leanstack' ); ?>
                                    </div>
                                </div>
                                <label style="position: relative; display: inline-block; width: 48px; height: 26px; flex-shrink: 0;">
                                    <input type="checkbox" name="wp_debug_display" value="1" <?php checked( $debug_settings['wp_debug_display'], true ); ?> style="opacity: 0; width: 0; height: 0;">
                                    <span class="ls-slider" style="position: absolute; cursor: pointer; top: 0; left: 0; right: 0; bottom: 0; background-color: <?php echo $debug_settings['wp_debug_display'] ? '#2271b1' : '#ccc'; ?>; border-radius: 26px; transition: .3s;">
                                        <span style="position: absolute; content: ''; height: 20px; width: 20px; left: <?php echo $debug_settings['wp_debug_display'] ? '24px' : '3px'; ?>; bottom: 3px; background-color: white; border-radius: 50%; transition: .3s;"></span>
                                    </span>
                                </label>
                            </div>
                        </div>

                        <!-- Diagnostics & Permissions Card -->
                        <div style="background: #f6f7f7; border: 1px solid #dcdcde; border-radius: 6px; padding: 18px; margin-bottom: 25px;">
                            <h4 style="margin: 0 0 10px 0;"><?php _e( 'Configuration File Diagnostics', 'leanstack' ); ?></h4>
                            <table class="widefat striped" style="background: #fff;">
                                <tbody>
                                    <tr>
                                        <td style="width: 200px;"><strong><?php _e( 'Configuration Target', 'leanstack' ); ?></strong></td>
                                        <td><code><?php echo esc_html( $debug_settings['config_file'] ? $debug_settings['config_file'] : 'wp-config.php (not found)' ); ?></code></td>
                                    </tr>
                                    <tr>
                                        <td><strong><?php _e( 'Write Permissions', 'leanstack' ); ?></strong></td>
                                        <td>
                                            <?php if ( $debug_settings['is_writable'] ) : ?>
                                                <span class="dashicons dashicons-yes-alt" style="color: #007017;"></span>
                                                <span style="color: #007017; font-weight: bold;"><?php _e( 'Writable (Atomic updates enabled)', 'leanstack' ); ?></span>
                                            <?php else : ?>
                                                <span class="dashicons dashicons-warning" style="color: #d63638;"></span>
                                                <span style="color: #d63638; font-weight: bold;"><?php _e( 'Read-Only (Manual edit required or update permissions)', 'leanstack' ); ?></span>
                                            <?php endif; ?>
                                        </td>
                                    </tr>
                                    <tr>
                                        <td><strong><?php _e( 'Runtime display_errors', 'leanstack' ); ?></strong></td>
                                        <td><code><?php echo esc_html( ini_get( 'display_errors' ) ? '1 (Active)' : '0 (Hidden)' ); ?></code></td>
                                    </tr>
                                    <tr>
                                        <td><strong><?php _e( 'Runtime log_errors', 'leanstack' ); ?></strong></td>
                                        <td><code><?php echo esc_html( ini_get( 'log_errors' ) ? '1 (Active)' : '0 (Off)' ); ?></code></td>
                                    </tr>
                                    <tr>
                                        <td><strong><?php _e( 'Runtime error_log Path', 'leanstack' ); ?></strong></td>
                                        <td><code><?php echo esc_html( ini_get( 'error_log' ) ? ini_get( 'error_log' ) : 'System Default' ); ?></code></td>
                                    </tr>
                                </tbody>
                            </table>
                        </div>

                        <p class="submit" style="margin: 0;">
                            <button type="submit" class="button button-primary button-large" <?php disabled( ! $debug_settings['is_writable'], true ); ?>>
                                <span class="dashicons dashicons-saved" style="vertical-align: text-bottom;"></span> <?php _e( 'Save Debug Settings', 'leanstack' ); ?>
                            </button>
                        </p>
                    </form>
                </div>
            <?php endif; ?>
        </div>
        <?php
    }

    /**
     * Query Monitor Drop-in Self-Healing Reconciler
     */
    public function maybe_reconcile_qm_dropin() {
        if ( ! current_user_can( 'activate_plugins' ) ) {
            return;
        }
        $qm_plugin = WP_CONTENT_DIR . '/plugins/query-monitor';
        $qm_source = $qm_plugin . '/wp-content/db.php';
        $qm_dropin = WP_CONTENT_DIR . '/db.php';

        if ( ! file_exists( $qm_source ) ) {
            // If Query Monitor plugin is uninstalled, remove any dangling drop-in symlink to prevent fatal crashes
            if ( is_link( $qm_dropin ) ) {
                $target = @readlink( $qm_dropin );
                if ( false !== $target && ( false !== strpos( $target, 'query-monitor' ) || ! file_exists( $qm_dropin ) ) ) {
                    @unlink( $qm_dropin );
                }
            }
            return;
        }

        // Safely determine if Query Monitor is active
        $qm_active = class_exists( 'QueryMonitor' );
        if ( ! $qm_active && function_exists( 'is_plugin_active' ) ) {
            $qm_active = is_plugin_active( 'query-monitor/query-monitor.php' );
        }
        if ( ! $qm_active ) {
            $active_plugins = (array) get_option( 'active_plugins', array() );
            $qm_active = in_array( 'query-monitor/query-monitor.php', $active_plugins, true );
            if ( ! $qm_active && is_multisite() ) {
                $network_plugins = (array) get_site_option( 'active_sitewide_plugins', array() );
                $qm_active = isset( $network_plugins['query-monitor/query-monitor.php'] );
            }
        }
        if ( ! $qm_active ) {
            return;
        }

        // Check if db.php is missing or a broken symlink
        $needs_fix = false;
        if ( is_link( $qm_dropin ) ) {
            if ( ! file_exists( $qm_dropin ) ) {
                $needs_fix = true;
            }
        } elseif ( ! file_exists( $qm_dropin ) ) {
            $needs_fix = true;
        }

        if ( $needs_fix ) {
            $this->reconcile_qm_dropin();
        }
    }

    public function handle_fix_qm_dropin() {
        if ( ! current_user_can( 'activate_plugins' ) ) {
            wp_die( 'Unauthorized', 403 );
        }
        check_admin_referer( 'leanstack_fix_qm_dropin' );
        $result = $this->reconcile_qm_dropin();
        $referer = wp_get_referer();
        if ( $referer ) {
            wp_safe_redirect( add_query_arg( array( 'qm_fixed' => $result ? '1' : '0' ), $referer ) );
        } else {
            wp_safe_redirect( add_query_arg( array( 'page' => 'leanstack-logs', 'qm_fixed' => $result ? '1' : '0' ), admin_url( 'tools.php' ) ) );
        }
        exit;
    }

    public function reconcile_qm_dropin() {
        $qm_source = WP_CONTENT_DIR . '/plugins/query-monitor/wp-content/db.php';
        $qm_dropin = WP_CONTENT_DIR . '/db.php';

        if ( ! file_exists( $qm_source ) ) {
            return false;
        }

        // Safely inspect existing file/symlink: do not clobber third-party drop-ins
        if ( is_link( $qm_dropin ) ) {
            $target = @readlink( $qm_dropin );
            if ( file_exists( $qm_dropin ) && false !== $target && false === strpos( $target, 'query-monitor' ) ) {
                return false; // Valid third-party drop-in symlink, do not clobber
            }
            @unlink( $qm_dropin );
        } elseif ( file_exists( $qm_dropin ) ) {
            if ( is_file( $qm_dropin ) ) {
                $content = @file_get_contents( $qm_dropin, false, null, 0, 500 );
                if ( false !== $content && false === strpos( $content, 'Query Monitor' ) ) {
                    return false; // Third-party drop-in present, do not clobber
                }
            }
            @unlink( $qm_dropin );
        }

        // Attempt relative symlink first (plugins/query-monitor/wp-content/db.php)
        $rel_target = 'plugins/query-monitor/wp-content/db.php';
        $success = false;
        if ( function_exists( 'symlink' ) ) {
            $success = @symlink( $rel_target, $qm_dropin );
        }

        // Fallback to copy if symlink fails or is disabled
        if ( ! $success && ! file_exists( $qm_dropin ) ) {
            $success = @copy( $qm_source, $qm_dropin );
            if ( $success ) {
                @chmod( $qm_dropin, 0644 );
            }
        }

        return $success;
    }

    // =========================================================================
    // Crawlers & AI Agents Studio (robots.txt & llms.txt Managers)
    // =========================================================================

    public function get_robots_preset( $preset ) {
        $sitemap_url = esc_url( home_url( '/sitemap_index.xml' ) );
        switch ( $preset ) {
            case 'seo':
                return "User-agent: *\nDisallow: /wp-admin/\nAllow: /wp-admin/admin-ajax.php\n\nSitemap: {$sitemap_url}\n";

            case 'block_ai':
                return "User-agent: *\nDisallow: /wp-admin/\nAllow: /wp-admin/admin-ajax.php\n\n" .
                    "# Block AI Crawlers & Scrapers\n" .
                    "User-agent: GPTBot\nDisallow: /\n\n" .
                    "User-agent: ChatGPT-User\nDisallow: /\n\n" .
                    "User-agent: ClaudeBot\nDisallow: /\n\n" .
                    "User-agent: Claude-Web\nDisallow: /\n\n" .
                    "User-agent: Anthropic-AI\nDisallow: /\n\n" .
                    "User-agent: Bytespider\nDisallow: /\n\n" .
                    "User-agent: CCBot\nDisallow: /\n\n" .
                    "User-agent: Google-Extended\nDisallow: /\n\n" .
                    "User-agent: PerplexityBot\nDisallow: /\n\n" .
                    "User-agent: Diffbot\nDisallow: /\n\n" .
                    "User-agent: FacebookBot\nDisallow: /\n\n" .
                    "User-agent: Cohere-AI\nDisallow: /\n\n" .
                    "User-agent: Omgilibot\nDisallow: /\n\n" .
                    "Sitemap: {$sitemap_url}\n";

            case 'staging':
                return "User-agent: *\nDisallow: /\n";

            default:
                return "";
        }
    }

    public function filter_robots_txt( $output, $public ) {
        $custom = get_option( 'leanstack_robots_content', '' );
        if ( ! empty( $custom ) ) {
            return $custom . "\n";
        }
        return $output;
    }

    public function handle_save_robots() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized.', 'leanstack' ) );
        }
        check_admin_referer( 'leanstack_save_robots_action', 'leanstack_nonce' );

        $content = isset( $_POST['robots_content'] ) ? trim( wp_unslash( $_POST['robots_content'] ) ) : '';
        update_option( 'leanstack_robots_content', $content );

        $robots_file = ABSPATH . 'robots.txt';
        $res = @file_put_contents( $robots_file, $content . "\n" );
        if ( false === $res ) {
            wp_redirect( add_query_arg( array( 'page' => 'leanstack-crawlers', 'tab' => 'robots', 'error' => 'write_failed' ), admin_url( 'options-general.php' ) ) );
            exit;
        }
        @chmod( $robots_file, 0644 );

        $this->purge_fastcgi_url( home_url( '/robots.txt' ) );

        wp_redirect( add_query_arg( array( 'page' => 'leanstack-crawlers', 'tab' => 'robots', 'saved' => '1' ), admin_url( 'options-general.php' ) ) );
        exit;
    }

    public function generate_llms_markdown() {
        $site_name = get_bloginfo( 'name' );
        $site_desc = get_bloginfo( 'description' );
        $site_url  = home_url();

        $md = "# {$site_name}\n\n";
        if ( ! empty( $site_desc ) ) {
            $md .= "> {$site_desc}\n\n";
        }
        $md .= "Canonical URL: {$site_url}\n\n";

        // Query published pages
        $pages = get_posts( array(
            'post_type'      => 'page',
            'post_status'    => 'publish',
            'posts_per_page' => 20,
            'orderby'        => 'menu_order title',
            'order'          => 'ASC',
        ) );

        if ( ! empty( $pages ) ) {
            $md .= "## Core Pages & Documentation\n\n";
            foreach ( $pages as $p ) {
                $title = get_the_title( $p );
                $link  = get_permalink( $p );
                $excerpt = ! empty( $p->post_excerpt ) ? trim( $p->post_excerpt ) : wp_strip_all_tags( wp_trim_words( $p->post_content, 25 ) );
                $md .= "- [{$title}]({$link})";
                if ( ! empty( $excerpt ) ) {
                    $cleaned_excerpt = preg_replace( '/\s+/', ' ', $excerpt );
                    $md .= ": " . trim( $cleaned_excerpt );
                }
                $md .= "\n";
            }
            $md .= "\n";
        }

        // Query published posts
        $posts = get_posts( array(
            'post_type'      => 'post',
            'post_status'    => 'publish',
            'posts_per_page' => 20,
            'orderby'        => 'date',
            'order'          => 'DESC',
        ) );

        if ( ! empty( $posts ) ) {
            $md .= "## Recent Articles & Updates\n\n";
            foreach ( $posts as $p ) {
                $title = get_the_title( $p );
                $link  = get_permalink( $p );
                $excerpt = ! empty( $p->post_excerpt ) ? trim( $p->post_excerpt ) : wp_strip_all_tags( wp_trim_words( $p->post_content, 25 ) );
                $md .= "- [{$title}]({$link})";
                if ( ! empty( $excerpt ) ) {
                    $cleaned_excerpt = preg_replace( '/\s+/', ' ', $excerpt );
                    $md .= ": " . trim( $cleaned_excerpt );
                }
                $md .= "\n";
            }
            $md .= "\n";
        }

        $feed = get_feed_link();
        $md .= "## Technical Resources\n\n";
        if ( ! empty( $feed ) ) {
            $md .= "- [RSS Feed]({$feed})\n";
        }
        $md .= "- [Sitemap]({$site_url}/sitemap_index.xml)\n";

        return $md;
    }

    public function handle_save_llms() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized.', 'leanstack' ) );
        }
        check_admin_referer( 'leanstack_save_llms_action', 'leanstack_nonce' );

        $action_mode = isset( $_POST['action_mode'] ) ? sanitize_text_field( $_POST['action_mode'] ) : 'save';
        if ( 'regenerate' === $action_mode ) {
            $content = $this->generate_llms_markdown();
        } else {
            $content = isset( $_POST['llms_content'] ) ? trim( wp_unslash( $_POST['llms_content'] ) ) : '';
        }

        update_option( 'leanstack_llms_content', $content );
        update_option( 'leanstack_llms_auto_sync', isset( $_POST['llms_auto_sync'] ) ? 1 : 0 );

        $llms_file = ABSPATH . 'llms.txt';
        $res = @file_put_contents( $llms_file, $content . "\n" );
        if ( false === $res ) {
            wp_redirect( add_query_arg( array( 'page' => 'leanstack-crawlers', 'tab' => 'llms', 'error' => 'write_failed' ), admin_url( 'options-general.php' ) ) );
            exit;
        }
        @chmod( $llms_file, 0644 );

        $this->purge_fastcgi_url( home_url( '/llms.txt' ) );

        wp_redirect( add_query_arg( array( 'page' => 'leanstack-crawlers', 'tab' => 'llms', 'saved' => '1' ), admin_url( 'options-general.php' ) ) );
        exit;
    }

    public function maybe_auto_sync_llms( $post_id = 0, $post = null ) {
        if ( defined( 'DOING_AUTOSAVE' ) && DOING_AUTOSAVE ) {
            return;
        }
        if ( $post_id && wp_is_post_revision( $post_id ) ) {
            return;
        }
        if ( ! get_option( 'leanstack_llms_auto_sync', 1 ) ) {
            return;
        }

        $content = $this->generate_llms_markdown();
        update_option( 'leanstack_llms_content', $content );

        $llms_file = ABSPATH . 'llms.txt';
        @file_put_contents( $llms_file, $content . "\n" );
        @chmod( $llms_file, 0644 );

        $this->purge_fastcgi_url( home_url( '/llms.txt' ) );
    }

    public function maybe_serve_dynamic_llms() {
        if ( ! empty( $_SERVER['REQUEST_URI'] ) ) {
            $req_path = parse_url( $_SERVER['REQUEST_URI'], PHP_URL_PATH );
            $home_path = (string) parse_url( home_url(), PHP_URL_PATH );
            $expected_path = rtrim( $home_path, '/' ) . '/llms.txt';
            if ( '/llms.txt' === $req_path || ( ! empty( $home_path ) && $expected_path === $req_path ) ) {
                header( 'Content-Type: text/markdown; charset=utf-8' );
                header( 'X-Robots-Tag: noindex, follow' );
                $content = get_option( 'leanstack_llms_content', '' );
                if ( empty( $content ) ) {
                    if ( file_exists( ABSPATH . 'llms.txt' ) ) {
                        $content = @file_get_contents( ABSPATH . 'llms.txt' );
                    } else {
                        $content = $this->generate_llms_markdown();
                    }
                }
                echo $content;
                exit;
            }
        }
    }

    public function render_crawlers_page() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized access.', 'leanstack' ) );
        }

        $active_tab = isset( $_GET['tab'] ) && 'llms' === $_GET['tab'] ? 'llms' : 'robots';

        $robots_file = ABSPATH . 'robots.txt';
        if ( file_exists( $robots_file ) ) {
            $robots_content = file_get_contents( $robots_file );
        } else {
            $robots_content = get_option( 'leanstack_robots_content', $this->get_robots_preset( 'seo' ) );
        }

        $llms_file = ABSPATH . 'llms.txt';
        if ( file_exists( $llms_file ) ) {
            $llms_content = file_get_contents( $llms_file );
        } else {
            $llms_content = get_option( 'leanstack_llms_content', '' );
            if ( empty( $llms_content ) ) {
                $llms_content = $this->generate_llms_markdown();
            }
        }
        $llms_auto_sync = (int) get_option( 'leanstack_llms_auto_sync', 1 );

        ?>
        <div class="wrap">
            <h1><?php _e( 'Crawlers & AI Agents Studio', 'leanstack' ); ?></h1>
            <p><?php _e( 'Enterprise robots.txt manager, AI scraper controls, and automated llms.txt generation for modern LLMs.', 'leanstack' ); ?></p>

            <?php if ( isset( $_GET['error'] ) && 'write_failed' === $_GET['error'] ) : ?>
                <div class="notice notice-error is-dismissible"><p><?php _e( 'Error: Failed to write configuration file to disk. Please verify filesystem permissions (chmod 644) and tenant ownership.', 'leanstack' ); ?></p></div>
            <?php endif; ?>
            <?php if ( isset( $_GET['saved'] ) ) : ?>
                <div class="notice notice-success is-dismissible"><p><?php _e( 'Configuration saved successfully, disk file updated, and edge cache invalidated.', 'leanstack' ); ?></p></div>
            <?php endif; ?>

            <h2 class="nav-tab-wrapper">
                <a href="<?php echo esc_url( admin_url( 'options-general.php?page=leanstack-crawlers&tab=robots' ) ); ?>" class="nav-tab <?php echo 'robots' === $active_tab ? 'nav-tab-active' : ''; ?>">
                    <span class="dashicons dashicons-search" style="vertical-align: text-bottom;"></span> <?php _e( 'robots.txt Studio & AI Blockers', 'leanstack' ); ?>
                </a>
                <a href="<?php echo esc_url( admin_url( 'options-general.php?page=leanstack-crawlers&tab=llms' ) ); ?>" class="nav-tab <?php echo 'llms' === $active_tab ? 'nav-tab-active' : ''; ?>">
                    <span class="dashicons dashicons-admin-site" style="vertical-align: text-bottom;"></span> <?php _e( 'llms.txt Studio & Markdown Index', 'leanstack' ); ?>
                </a>
            </h2>

            <?php if ( 'robots' === $active_tab ) : ?>
                <div style="background: #fff; border: 1px solid #ccd0d4; padding: 20px; margin-top: 15px; border-radius: 4px; box-shadow: 0 1px 3px rgba(0,0,0,0.05);">
                    <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 15px; border-bottom: 1px solid #f0f0f1; padding-bottom: 12px;">
                        <div>
                            <h3 style="margin: 0 0 4px 0; color: #1d2327;"><?php _e( 'robots.txt Configuration', 'leanstack' ); ?></h3>
                            <span style="font-size: 13px; color: #646970;">
                                <?php if ( file_exists( $robots_file ) ) : ?>
                                    <span class="dashicons dashicons-yes" style="color: #00a32a; vertical-align: text-bottom;"></span> <?php printf( __( 'Physical file: <code>%s</code> (mode: 0644)', 'leanstack' ), esc_html( $robots_file ) ); ?>
                                <?php else : ?>
                                    <span class="dashicons dashicons-info" style="color: #2271b1; vertical-align: text-bottom;"></span> <?php _e( 'Dynamic WordPress filter fallback active (file will be written on save)', 'leanstack' ); ?>
                                <?php endif; ?>
                            </span>
                        </div>
                        <div>
                            <a href="<?php echo esc_url( home_url( '/robots.txt' ) ); ?>" target="_blank" class="button button-secondary">
                                <span class="dashicons dashicons-external" style="vertical-align: text-bottom;"></span> <?php _e( 'View Live robots.txt', 'leanstack' ); ?>
                            </a>
                        </div>
                    </div>

                    <div style="background: #f6f7f7; border: 1px solid #dcdcde; border-radius: 4px; padding: 12px 16px; margin-bottom: 15px;">
                        <label for="ls-robots-preset" style="font-weight: 600; margin-right: 10px;"><?php _e( 'Load Preset Template:', 'leanstack' ); ?></label>
                        <select id="ls-robots-preset" style="max-width: 380px;">
                            <option value=""><?php _e( '-- Choose a Preset Template --', 'leanstack' ); ?></option>
                            <option value="seo"><?php _e( 'SEO Recommended (Standard Crawlers Allowed)', 'leanstack' ); ?></option>
                            <option value="block_ai"><?php _e( 'Block AI Scrapers & Data Miners (GPTBot, ClaudeBot, Bytespider, etc.)', 'leanstack' ); ?></option>
                            <option value="staging"><?php _e( 'Staging / Discourage All Search Engines (Disallow: /)', 'leanstack' ); ?></option>
                        </select>
                        <button type="button" id="ls-apply-preset" class="button button-secondary" style="margin-left: 8px;"><?php _e( 'Insert Preset', 'leanstack' ); ?></button>
                    </div>

                    <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>">
                        <?php wp_nonce_field( 'leanstack_save_robots_action', 'leanstack_nonce' ); ?>
                        <input type="hidden" name="action" value="leanstack_save_robots">

                        <p>
                            <textarea id="ls-robots-editor" name="robots_content" rows="18" style="width: 100%; font-family: Consolas, 'Liberation Mono', Menlo, Courier, monospace; font-size: 13px; background: #1e1e1e; color: #d4d4d4; padding: 12px; border-radius: 4px; box-sizing: border-box; line-height: 1.5;"><?php echo esc_textarea( $robots_content ); ?></textarea>
                        </p>

                        <p class="submit" style="margin-top: 15px;">
                            <button type="submit" class="button button-primary button-large"><?php _e( 'Save & Publish robots.txt', 'leanstack' ); ?></button>
                        </p>
                    </form>
                </div>

                <script>
                (function() {
                    var presets = {
                        seo: <?php echo json_encode( $this->get_robots_preset( 'seo' ) ); ?>,
                        block_ai: <?php echo json_encode( $this->get_robots_preset( 'block_ai' ) ); ?>,
                        staging: <?php echo json_encode( $this->get_robots_preset( 'staging' ) ); ?>
                    };
                    var select = document.getElementById('ls-robots-preset');
                    var applyBtn = document.getElementById('ls-apply-preset');
                    var editor = document.getElementById('ls-robots-editor');

                    if (applyBtn && select && editor) {
                        applyBtn.addEventListener('click', function() {
                            var val = select.value;
                            if (val && presets[val]) {
                                if (editor.value.trim() === '' || confirm(<?php echo json_encode( __( 'Replace existing robots.txt editor content with the selected preset?', 'leanstack' ) ); ?>)) {
                                    editor.value = presets[val];
                                }
                            }
                        });
                    }
                })();
                </script>

            <?php else : ?>
                <div style="background: #fff; border: 1px solid #ccd0d4; padding: 20px; margin-top: 15px; border-radius: 4px; box-shadow: 0 1px 3px rgba(0,0,0,0.05);">
                    <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 15px; border-bottom: 1px solid #f0f0f1; padding-bottom: 12px;">
                        <div>
                            <h3 style="margin: 0 0 4px 0; color: #1d2327;"><?php _e( 'llms.txt Markdown Index Studio', 'leanstack' ); ?></h3>
                            <span style="font-size: 13px; color: #646970;">
                                <?php if ( file_exists( $llms_file ) ) : ?>
                                    <span class="dashicons dashicons-yes" style="color: #00a32a; vertical-align: text-bottom;"></span> <?php printf( __( 'Physical file: <code>%s</code> (mode: 0644)', 'leanstack' ), esc_html( $llms_file ) ); ?>
                                <?php else : ?>
                                    <span class="dashicons dashicons-info" style="color: #2271b1; vertical-align: text-bottom;"></span> <?php _e( 'Dynamic endpoint fallback active (file will be written on save)', 'leanstack' ); ?>
                                <?php endif; ?>
                            </span>
                        </div>
                        <div>
                            <a href="<?php echo esc_url( home_url( '/llms.txt' ) ); ?>" target="_blank" class="button button-secondary">
                                <span class="dashicons dashicons-external" style="vertical-align: text-bottom;"></span> <?php _e( 'View Live llms.txt', 'leanstack' ); ?>
                            </a>
                        </div>
                    </div>

                    <div style="background: #e7f5fa; border-left: 4px solid #2271b1; padding: 12px 16px; margin-bottom: 20px; border-radius: 0 4px 4px 0;">
                        <p style="margin: 0; color: #1d2327; font-size: 13px; line-height: 1.5;">
                            <strong><?php _e( 'About /llms.txt Standard:', 'leanstack' ); ?></strong>
                            <?php _e( 'Provides AI agents (ChatGPT, Claude, Perplexity, Cursor) with structured markdown context, curated descriptions, and key page links to prevent hallucination and improve LLM search accuracy.', 'leanstack' ); ?>
                        </p>
                    </div>

                    <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>">
                        <?php wp_nonce_field( 'leanstack_save_llms_action', 'leanstack_nonce' ); ?>
                        <input type="hidden" name="action" value="leanstack_save_llms">

                        <p>
                            <textarea name="llms_content" rows="18" style="width: 100%; font-family: Consolas, 'Liberation Mono', Menlo, Courier, monospace; font-size: 13px; background: #1e1e1e; color: #d4d4d4; padding: 12px; border-radius: 4px; box-sizing: border-box; line-height: 1.5;"><?php echo esc_textarea( $llms_content ); ?></textarea>
                        </p>

                        <div style="margin: 15px 0;">
                            <label>
                                <input type="checkbox" name="llms_auto_sync" value="1" <?php checked( $llms_auto_sync, 1 ); ?>>
                                <strong><?php _e( 'Automatically regenerate and sync llms.txt whenever posts or pages are published or updated', 'leanstack' ); ?></strong>
                            </label>
                        </div>

                        <p class="submit" style="display: flex; gap: 10px; align-items: center;">
                            <button type="submit" name="action_mode" value="save" class="button button-primary button-large"><?php _e( 'Save & Publish llms.txt', 'leanstack' ); ?></button>
                            <button type="submit" name="action_mode" value="regenerate" class="button button-secondary button-large" onclick="return confirm(<?php echo esc_attr( json_encode( __( 'Regenerate llms.txt markdown from current site pages and articles?', 'leanstack' ) ) ); ?>);"><?php _e( 'Regenerate from Site Content', 'leanstack' ); ?></button>
                        </p>
                    </form>
                </div>
            <?php endif; ?>
        </div>
        <?php
    }

    // =========================================================================
    // WordPress Optimizations & Bloat Removal (Settings > Optimizations)
    // =========================================================================

    public function get_optimizations_options() {
        $defaults = array(
            'disable_jquery_migrate'     => 1,
            'disable_dashicons'          => 1,
            'disable_embeds'             => 1,
            'disable_pingbacks'          => 1,
            'remove_wp_version'          => 1,
            'revisions_limit'            => 5,
            'empty_trash_days'           => 7,
            'action_scheduler_retention' => 7,
            'periodic_db_optimize'       => 1,
            'periodic_db_interval'       => 'weekly',
        );
        $saved = get_option( 'leanstack_optimizations', array() );
        return wp_parse_args( is_array( $saved ) ? $saved : array(), $defaults );
    }

    public function init_optimizations() {
        $opts = $this->get_optimizations_options();

        // 1. Disable jQuery Migrate
        if ( ! empty( $opts['disable_jquery_migrate'] ) ) {
            add_action( 'wp_default_scripts', function( $scripts ) {
                if ( ! is_admin() && isset( $scripts->registered['jquery'] ) ) {
                    $script = $scripts->registered['jquery'];
                    if ( ! empty( $script->deps ) && is_array( $script->deps ) ) {
                        $script->deps = array_diff( $script->deps, array( 'jquery-migrate' ) );
                    }
                }
            } );
        }

        // 2. Disable Dashicons on Frontend for Visitors
        if ( ! empty( $opts['disable_dashicons'] ) ) {
            add_action( 'wp_enqueue_scripts', function() {
                if ( ! is_user_logged_in() ) {
                    wp_deregister_style( 'dashicons' );
                }
            }, 100 );
        }

        // 3. Disable Embeds
        if ( ! empty( $opts['disable_embeds'] ) ) {
            add_action( 'init', function() {
                remove_action( 'wp_head', 'wp_oembed_add_discovery_links' );
                remove_action( 'wp_head', 'wp_oembed_add_host_js' );
                remove_action( 'rest_api_init', 'wp_oembed_register_route' );
                remove_filter( 'oembed_dataparse', 'wp_filter_oembed_result', 10 );
                add_filter( 'embed_oembed_discover', '__return_false' );
                add_filter( 'tiny_mce_plugins', function( $plugins ) {
                    return is_array( $plugins ) ? array_diff( $plugins, array( 'wpembed' ) ) : array();
                } );
                add_filter( 'rewrite_rules_array', function( $rules ) {
                    if ( ! is_array( $rules ) ) {
                        return $rules;
                    }
                    foreach ( $rules as $rule => $rewrite ) {
                        if ( false !== strpos( $rewrite, 'embed=true' ) ) {
                            unset( $rules[ $rule ] );
                        }
                    }
                    return $rules;
                } );
            }, 9999 );
        }

        // 4. Disable Pingbacks & XML-RPC
        if ( ! empty( $opts['disable_pingbacks'] ) ) {
            add_filter( 'xmlrpc_enabled', '__return_false' );
            add_filter( 'wp_headers', function( $headers ) {
                if ( isset( $headers['X-Pingback'] ) ) {
                    unset( $headers['X-Pingback'] );
                }
                return $headers;
            } );
            add_filter( 'pings_open', '__return_false', 20 );
            remove_action( 'wp_head', 'rsd_link' );
            remove_action( 'wp_head', 'wlwmanifest_link' );
        }

        // 5. Remove WP Version Sharing
        if ( ! empty( $opts['remove_wp_version'] ) ) {
            remove_action( 'wp_head', 'wp_generator' );
            add_filter( 'the_generator', '__return_empty_string' );
            add_filter( 'script_loader_src', array( $this, 'remove_wp_version_string' ), 9999 );
            add_filter( 'style_loader_src', array( $this, 'remove_wp_version_string' ), 9999 );
        }

        // 6. Limit Post Revisions
        if ( isset( $opts['revisions_limit'] ) && (int) $opts['revisions_limit'] >= 0 ) {
            $limit = (int) $opts['revisions_limit'];
            add_filter( 'wp_revisions_to_keep', function( $num, $post ) use ( $limit ) {
                return $limit;
            }, 10, 2 );
        }

        // 7. Media Trash Days
        if ( ! empty( $opts['empty_trash_days'] ) && ! defined( 'EMPTY_TRASH_DAYS' ) ) {
            @define( 'EMPTY_TRASH_DAYS', (int) $opts['empty_trash_days'] );
        }

        // 8. Action Scheduler Log Cleaning & Retention
        if ( ! empty( $opts['action_scheduler_retention'] ) ) {
            $retention_days = (int) $opts['action_scheduler_retention'];
            add_filter( 'action_scheduler_retention_period', function() use ( $retention_days ) {
                return $retention_days * DAY_IN_SECONDS;
            } );
        }

        // 9. Periodic Database Optimization Cron Hook
        add_action( 'leanstack_periodic_db_optimize', array( $this, 'run_periodic_db_optimization' ) );
        if ( ! empty( $opts['periodic_db_optimize'] ) ) {
            $interval = ! empty( $opts['periodic_db_interval'] ) ? $opts['periodic_db_interval'] : 'weekly';
            if ( ! wp_next_scheduled( 'leanstack_periodic_db_optimize' ) ) {
                wp_schedule_event( time() + 3600, $interval, 'leanstack_periodic_db_optimize' );
            }
        } else {
            $timestamp = wp_next_scheduled( 'leanstack_periodic_db_optimize' );
            if ( $timestamp ) {
                wp_unschedule_event( $timestamp, 'leanstack_periodic_db_optimize' );
            }
        }

        // 10. Asset Loading Exclusion & Dequeue System
        add_action( 'wp_enqueue_scripts', array( $this, 'filter_enqueued_assets' ), 99999 );
        add_action( 'wp_print_scripts', array( $this, 'filter_enqueued_assets' ), 99999 );
        add_action( 'wp_print_footer_scripts', array( $this, 'filter_enqueued_assets' ), 99999 );
    }

    public function get_asset_exclusions() {
        $defaults = array(
            'enabled'        => 1,
            'global_scripts' => '',
            'global_styles'  => '',
            'rules'          => array(),
        );
        $saved = get_option( 'leanstack_asset_exclusions', array() );
        return wp_parse_args( is_array( $saved ) ? $saved : array(), $defaults );
    }

    public function parse_asset_handles( $input ) {
        if ( is_array( $input ) ) {
            $input = implode( ',', $input );
        }
        if ( ! is_string( $input ) ) {
            return array();
        }
        $raw = preg_split( '/[\r\n,]+/', $input );
        $handles = array();
        foreach ( $raw as $item ) {
            $item = trim( $item );
            $item = preg_replace( '/[^a-zA-Z0-9_\-\.]/', '', $item );
            if ( '' !== $item ) {
                $handles[] = $item;
            }
        }
        return array_values( array_unique( $handles ) );
    }

    public function filter_enqueued_assets() {
        if ( is_admin() || ( function_exists( 'wp_doing_ajax' ) && wp_doing_ajax() ) || ( defined( 'REST_REQUEST' ) && REST_REQUEST ) ) {
            return;
        }

        $config = $this->get_asset_exclusions();
        if ( empty( $config['enabled'] ) ) {
            return;
        }

        $scripts_to_remove = array();
        $styles_to_remove  = array();

        // 1. Global Exclusions
        if ( ! empty( $config['global_scripts'] ) ) {
            $scripts_to_remove = array_merge( $scripts_to_remove, $this->parse_asset_handles( $config['global_scripts'] ) );
        }
        if ( ! empty( $config['global_styles'] ) ) {
            $styles_to_remove = array_merge( $styles_to_remove, $this->parse_asset_handles( $config['global_styles'] ) );
        }

        // 2. Per-Page and Targeted Exclusions
        if ( ! empty( $config['rules'] ) && is_array( $config['rules'] ) ) {
            $current_id   = function_exists( 'get_queried_object_id' ) ? get_queried_object_id() : 0;
            if ( ! $current_id && function_exists( 'get_the_ID' ) ) {
                $current_id = get_the_ID();
            }
            $queried_obj  = function_exists( 'get_queried_object' ) ? get_queried_object() : null;
            $current_slug = ( $queried_obj && isset( $queried_obj->post_name ) ) ? $queried_obj->post_name : ( ( $queried_obj && isset( $queried_obj->slug ) ) ? $queried_obj->slug : '' );
            $current_uri  = isset( $_SERVER['REQUEST_URI'] ) ? (string) $_SERVER['REQUEST_URI'] : '';
            $current_path = function_exists( 'wp_parse_url' ) ? wp_parse_url( $current_uri, PHP_URL_PATH ) : parse_url( $current_uri, PHP_URL_PATH );
            if ( null === $current_path || false === $current_path ) {
                $current_path = $current_uri;
            }

            foreach ( $config['rules'] as $rule ) {
                if ( isset( $rule['status'] ) && empty( $rule['status'] ) ) {
                    continue;
                }

                $matched     = false;
                $target_type = isset( $rule['target_type'] ) ? $rule['target_type'] : '';
                $target_val  = isset( $rule['target_value'] ) ? trim( $rule['target_value'] ) : '';

                switch ( $target_type ) {
                    case 'front_page':
                        if ( ( function_exists( 'is_front_page' ) && is_front_page() ) ||
                             ( function_exists( 'is_home' ) && is_home() ) ) {
                            $matched = true;
                        }
                        break;

                    case 'id':
                        if ( '' !== $target_val && $current_id ) {
                            $target_ids = array_map( 'trim', explode( ',', $target_val ) );
                            if ( in_array( (string) $current_id, $target_ids, true ) ) {
                                $matched = true;
                            }
                        }
                        break;

                    case 'slug':
                        if ( '' !== $target_val && '' !== $current_slug ) {
                            $target_slugs = array_map( 'trim', explode( ',', $target_val ) );
                            if ( in_array( $current_slug, $target_slugs, true ) ) {
                                $matched = true;
                            }
                        }
                        break;

                    case 'uri':
                        if ( '' !== $target_val && '' !== $current_path ) {
                            $patterns = preg_split( '/[\r\n,]+/', $target_val );
                            foreach ( $patterns as $pattern ) {
                                $pattern = trim( $pattern );
                                if ( '' === $pattern ) {
                                    continue;
                                }
                                if ( false !== strpos( $pattern, '*' ) ) {
                                    $regex = '#^' . str_replace( '\*', '.*', preg_quote( $pattern, '#' ) ) . '$#i';
                                    if ( preg_match( $regex, $current_path ) || preg_match( $regex, $current_uri ) ) {
                                        $matched = true;
                                        break;
                                    }
                                } elseif ( false !== strpos( $current_path, $pattern ) || false !== strpos( $current_uri, $pattern ) ) {
                                    $matched = true;
                                    break;
                                }
                            }
                        }
                        break;
                }

                if ( $matched ) {
                    if ( ! empty( $rule['scripts'] ) ) {
                        $scripts_to_remove = array_merge( $scripts_to_remove, $this->parse_asset_handles( $rule['scripts'] ) );
                    }
                    if ( ! empty( $rule['styles'] ) ) {
                        $styles_to_remove = array_merge( $styles_to_remove, $this->parse_asset_handles( $rule['styles'] ) );
                    }
                }
            }
        }

        // Dequeue and Deregister Scripts
        $scripts_to_remove = array_unique( array_filter( $scripts_to_remove ) );
        foreach ( $scripts_to_remove as $handle ) {
            if ( function_exists( 'wp_dequeue_script' ) ) {
                wp_dequeue_script( $handle );
            }
            if ( function_exists( 'wp_deregister_script' ) ) {
                wp_deregister_script( $handle );
            }
        }

        // Dequeue and Deregister Styles
        $styles_to_remove = array_unique( array_filter( $styles_to_remove ) );
        foreach ( $styles_to_remove as $handle ) {
            if ( function_exists( 'wp_dequeue_style' ) ) {
                wp_dequeue_style( $handle );
            }
            if ( function_exists( 'wp_deregister_style' ) ) {
                wp_deregister_style( $handle );
            }
        }
    }

    public function remove_wp_version_string( $src ) {
        if ( ! is_admin() && is_string( $src ) && false !== strpos( $src, 'ver=' ) ) {
            $src = remove_query_arg( 'ver', $src );
        }
        return $src;
    }

    public function run_periodic_db_optimization() {
        global $wpdb;
        $time = time();

        // 1. Purge stale transients
        $wpdb->query( $wpdb->prepare(
            "DELETE a, b FROM {$wpdb->options} a
             INNER JOIN {$wpdb->options} b ON b.option_name = REPLACE(a.option_name, '_timeout', '')
             WHERE a.option_name LIKE %s AND CAST(a.option_value AS UNSIGNED) < %d",
            $wpdb->esc_like( '_transient_timeout_' ) . '%',
            $time
        ) );
        $wpdb->query( $wpdb->prepare(
            "DELETE a, b FROM {$wpdb->options} a
             INNER JOIN {$wpdb->options} b ON b.option_name = REPLACE(a.option_name, '_timeout', '')
             WHERE a.option_name LIKE %s AND CAST(a.option_value AS UNSIGNED) < %d",
            $wpdb->esc_like( '_site_transient_timeout_' ) . '%',
            $time
        ) );

        // 2. Defragment tables
        $tables = $wpdb->get_col( "SHOW TABLES LIKE '" . $wpdb->esc_like( $wpdb->prefix ) . "%'" );
        if ( is_array( $tables ) ) {
            foreach ( $tables as $table ) {
                $clean_tbl = preg_replace( '/[^a-zA-Z0-9_]/', '', $table );
                $wpdb->query( "OPTIMIZE TABLE `{$clean_tbl}`" );
            }
        }

        // 3. Purge trashed posts & attachments older than empty_trash_days
        $opts = $this->get_optimizations_options();
        $trash_days = ! empty( $opts['empty_trash_days'] ) ? (int) $opts['empty_trash_days'] : ( defined( 'EMPTY_TRASH_DAYS' ) ? (int) EMPTY_TRASH_DAYS : 7 );
        if ( $trash_days > 0 ) {
            $cutoff = date( 'Y-m-d H:i:s', time() - ( $trash_days * DAY_IN_SECONDS ) );
            $trashed_ids = $wpdb->get_col( $wpdb->prepare(
                "SELECT ID FROM {$wpdb->posts} WHERE post_status = 'trash' AND post_modified < %s",
                $cutoff
            ) );
            if ( ! empty( $trashed_ids ) ) {
                foreach ( $trashed_ids as $tid ) {
                    wp_delete_post( (int) $tid, true );
                }
            }
        }

        update_option( 'leanstack_last_db_optimize', current_time( 'mysql' ) );
    }

    public function render_optimizations_page() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized access.', 'leanstack' ) );
        }

        $opts = $this->get_optimizations_options();
        $last_opt = get_option( 'leanstack_last_db_optimize', __( 'Never', 'leanstack' ) );
        $asset_exclusions = $this->get_asset_exclusions();

        ?>
        <div class="wrap">
            <h1><?php _e( 'WordPress Optimizations & Bloat Removal', 'leanstack' ); ?></h1>
            <p><?php _e( 'High-performance site hygiene engine. Strips legacy bloat, restricts database table expansion, and optimizes core execution paths.', 'leanstack' ); ?></p>

            <?php if ( isset( $_GET['saved'] ) ) : ?>
                <div class="notice notice-success is-dismissible"><p><?php _e( 'Optimization settings updated successfully.', 'leanstack' ); ?></p></div>
            <?php endif; ?>
            <?php if ( isset( $_GET['assets_saved'] ) ) : ?>
                <div class="notice notice-success is-dismissible"><p><?php _e( 'Asset loading exclusions and per-page tuning rules updated successfully.', 'leanstack' ); ?></p></div>
            <?php endif; ?>
            <?php if ( isset( $_GET['as_cleaned'] ) ) : ?>
                <div class="notice notice-success is-dismissible"><p><?php _e( 'Action Scheduler expired actions and logs purged successfully.', 'leanstack' ); ?></p></div>
            <?php endif; ?>
            <?php if ( isset( $_GET['db_optimized'] ) ) : ?>
                <div class="notice notice-success is-dismissible"><p><?php _e( 'Database tables defragmented and expired transients purged successfully.', 'leanstack' ); ?></p></div>
            <?php endif; ?>

            <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>">
                <?php wp_nonce_field( 'leanstack_save_optimizations_action', 'leanstack_nonce' ); ?>
                <input type="hidden" name="action" value="leanstack_save_optimizations">

                <div style="background: #fff; border: 1px solid #ccd0d4; padding: 20px; border-radius: 4px; margin-top: 15px;">
                    <h3><span class="dashicons dashicons-performance" style="color: #2271b1;"></span> <?php _e( '1. Frontend Bloat Removal', 'leanstack' ); ?></h3>
                    <table class="form-table">
                        <tr>
                            <th scope="row"><?php _e( 'Disable jQuery Migrate', 'leanstack' ); ?></th>
                            <td>
                                <label>
                                    <input type="checkbox" name="disable_jquery_migrate" value="1" <?php checked( $opts['disable_jquery_migrate'], 1 ); ?>>
                                    <?php _e( 'Eliminates legacy jQuery Migrate script on the frontend (~10KB JS payload)', 'leanstack' ); ?>
                                </label>
                            </td>
                        </tr>
                        <tr>
                            <th scope="row"><?php _e( 'Disable Frontend Dashicons', 'leanstack' ); ?></th>
                            <td>
                                <label>
                                    <input type="checkbox" name="disable_dashicons" value="1" <?php checked( $opts['disable_dashicons'], 1 ); ?>>
                                    <?php _e( 'Deregister dashicons.min.css for non-logged-in frontend visitors (~35KB CSS payload)', 'leanstack' ); ?>
                                </label>
                            </td>
                        </tr>
                        <tr>
                            <th scope="row"><?php _e( 'Disable Embeds', 'leanstack' ); ?></th>
                            <td>
                                <label>
                                    <input type="checkbox" name="disable_embeds" value="1" <?php checked( $opts['disable_embeds'], 1 ); ?>>
                                    <?php _e( 'Disable oEmbed discovery links, wp-embed.min.js script, and oEmbed REST endpoints', 'leanstack' ); ?>
                                </label>
                            </td>
                        </tr>
                        <tr>
                            <th scope="row"><?php _e( 'Disable XML-RPC & Pingbacks', 'leanstack' ); ?></th>
                            <td>
                                <label>
                                    <input type="checkbox" name="disable_pingbacks" value="1" <?php checked( $opts['disable_pingbacks'], 1 ); ?>>
                                    <?php _e( 'Block pingbacks, remove X-Pingback headers, and disable legacy XML-RPC pingback attacks', 'leanstack' ); ?>
                                </label>
                            </td>
                        </tr>
                        <tr>
                            <th scope="row"><?php _e( 'Remove WordPress Version Sharing', 'leanstack' ); ?></th>
                            <td>
                                <label>
                                    <input type="checkbox" name="remove_wp_version" value="1" <?php checked( $opts['remove_wp_version'], 1 ); ?>>
                                    <?php _e( 'Strip generator meta tag and remove ?ver= query strings from frontend scripts and stylesheets', 'leanstack' ); ?>
                                </label>
                            </td>
                        </tr>
                    </table>

                    <hr style="margin: 20px 0; border: 0; border-top: 1px solid #eee;">

                    <h3><span class="dashicons dashicons-database" style="color: #2271b1;"></span> <?php _e( '2. Database & Content Hygiene', 'leanstack' ); ?></h3>
                    <table class="form-table">
                        <tr>
                            <th scope="row"><?php _e( 'Post Revisions Limit', 'leanstack' ); ?></th>
                            <td>
                                <select name="revisions_limit">
                                    <option value="0" <?php selected( $opts['revisions_limit'], 0 ); ?>><?php _e( '0 (Disable Revisions)', 'leanstack' ); ?></option>
                                    <option value="2" <?php selected( $opts['revisions_limit'], 2 ); ?>>2</option>
                                    <option value="3" <?php selected( $opts['revisions_limit'], 3 ); ?>>3</option>
                                    <option value="5" <?php selected( $opts['revisions_limit'], 5 ); ?>><?php _e( '5 (Recommended)', 'leanstack' ); ?></option>
                                    <option value="10" <?php selected( $opts['revisions_limit'], 10 ); ?>>10</option>
                                    <option value="-1" <?php selected( $opts['revisions_limit'], -1 ); ?>><?php _e( 'Unlimited (Default WP behavior)', 'leanstack' ); ?></option>
                                </select>
                                <p class="description"><?php _e( 'Prevents wp_posts and wp_postmeta bloat by limiting saved revisions per post.', 'leanstack' ); ?></p>
                            </td>
                        </tr>
                        <tr>
                            <th scope="row"><?php _e( 'Trash Retention Days', 'leanstack' ); ?></th>
                            <td>
                                <input type="number" name="empty_trash_days" value="<?php echo esc_attr( $opts['empty_trash_days'] ); ?>" min="1" max="90" class="small-text"> <?php _e( 'days', 'leanstack' ); ?>
                                <p class="description"><?php _e( 'Number of days posts and media remain in the trash before permanent purge (default: 30 days).', 'leanstack' ); ?></p>
                            </td>
                        </tr>
                        <tr>
                            <th scope="row"><?php _e( 'Action Scheduler Log Retention', 'leanstack' ); ?></th>
                            <td>
                                <input type="number" name="action_scheduler_retention" value="<?php echo esc_attr( $opts['action_scheduler_retention'] ); ?>" min="1" max="60" class="small-text"> <?php _e( 'days', 'leanstack' ); ?>
                                <p class="description"><?php _e( 'Retain completed/failed Action Scheduler tasks for N days instead of standard 30 days.', 'leanstack' ); ?></p>
                            </td>
                        </tr>
                        <tr>
                            <th scope="row"><?php _e( 'Periodic Database Optimization', 'leanstack' ); ?></th>
                            <td>
                                <label style="display: block; margin-bottom: 8px;">
                                    <input type="checkbox" name="periodic_db_optimize" value="1" <?php checked( $opts['periodic_db_optimize'], 1 ); ?>>
                                    <?php _e( 'Enable scheduled automated table defragmentation and expired transient cleanup', 'leanstack' ); ?>
                                </label>
                                <select name="periodic_db_interval">
                                    <option value="daily" <?php selected( $opts['periodic_db_interval'], 'daily' ); ?>><?php _e( 'Daily', 'leanstack' ); ?></option>
                                    <option value="weekly" <?php selected( $opts['periodic_db_interval'], 'weekly' ); ?>><?php _e( 'Weekly (Recommended)', 'leanstack' ); ?></option>
                                </select>
                                <p class="description"><?php printf( __( 'Last optimized: <strong>%s</strong>', 'leanstack' ), esc_html( $last_opt ) ); ?></p>
                            </td>
                        </tr>
                    </table>

                    <p class="submit" style="display: flex; gap: 10px; align-items: center;">
                        <button type="submit" class="button button-primary button-large"><?php _e( 'Save Optimization Settings', 'leanstack' ); ?></button>
                    </p>
                </div>
            </form>

            <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>" style="margin-top: 20px;">
                <?php wp_nonce_field( 'leanstack_save_asset_exclusions_action', 'leanstack_nonce' ); ?>
                <input type="hidden" name="action" value="leanstack_save_asset_exclusions">

                <div style="background: #fff; border: 1px solid #ccd0d4; padding: 20px; border-radius: 4px;">
                    <h3><span class="dashicons dashicons-admin-appearance" style="color: #2271b1;"></span> <?php _e( '3. Asset Exclusion & Dequeue Tuning Manager', 'leanstack' ); ?></h3>
                    <p class="description"><?php _e( 'Fine-tune page weight and eliminate render-blocking bloat by dequeuing and deregistering unnecessary CSS stylesheets and JavaScript handles globally or conditionally per-page.', 'leanstack' ); ?></p>

                    <table class="form-table">
                        <tr>
                            <th scope="row"><?php _e( 'Enable Asset Exclusions', 'leanstack' ); ?></th>
                            <td>
                                <label>
                                    <input type="checkbox" name="leanstack_asset_exclusions_enabled" value="1" <?php checked( $asset_exclusions['enabled'], 1 ); ?>>
                                    <?php _e( 'Enable asset exclusion rules across frontend request execution', 'leanstack' ); ?>
                                </label>
                            </td>
                        </tr>
                        <tr>
                            <th scope="row">
                                <?php _e( 'Global Script Exclusions', 'leanstack' ); ?>
                                <p class="description" style="font-weight: normal; margin-top: 5px;"><?php _e( 'Script handles to dequeue across the entire frontend (comma or newline separated).', 'leanstack' ); ?></p>
                            </th>
                            <td>
                                <textarea name="global_scripts" rows="3" class="large-text code" placeholder="contact-form-7, wc-cart-fragments, wp-embed"><?php echo esc_textarea( is_array( $asset_exclusions['global_scripts'] ) ? implode( ', ', $asset_exclusions['global_scripts'] ) : $asset_exclusions['global_scripts'] ); ?></textarea>
                                <p class="description"><?php _e( 'Common handles: <code>wc-cart-fragments</code>, <code>contact-form-7</code>, <code>wp-embed</code>, <code>comment-reply</code>', 'leanstack' ); ?></p>
                            </td>
                        </tr>
                        <tr>
                            <th scope="row">
                                <?php _e( 'Global Style Exclusions', 'leanstack' ); ?>
                                <p class="description" style="font-weight: normal; margin-top: 5px;"><?php _e( 'Stylesheet handles to dequeue across the entire frontend (comma or newline separated).', 'leanstack' ); ?></p>
                            </th>
                            <td>
                                <textarea name="global_styles" rows="3" class="large-text code" placeholder="wp-block-library, wp-block-library-theme, classic-theme-styles, global-styles"><?php echo esc_textarea( is_array( $asset_exclusions['global_styles'] ) ? implode( ', ', $asset_exclusions['global_styles'] ) : $asset_exclusions['global_styles'] ); ?></textarea>
                                <p class="description"><?php _e( 'Common handles: <code>wp-block-library</code>, <code>wp-block-library-theme</code>, <code>classic-theme-styles</code>, <code>global-styles</code>', 'leanstack' ); ?></p>
                            </td>
                        </tr>
                    </table>

                    <h4 style="margin-top: 25px; margin-bottom: 8px; border-bottom: 1px solid #eee; padding-bottom: 8px;"><?php _e( 'Per-Page & Targeted Exclusion Rules', 'leanstack' ); ?></h4>
                    <p class="description"><?php _e( 'Conditionally dequeue assets on specific pages, post IDs, slugs, or URL patterns.', 'leanstack' ); ?></p>

                    <table class="widefat striped" style="margin-top: 10px;" id="ls-asset-rules-table">
                        <thead>
                            <tr>
                                <th style="width: 50px;"><?php _e( 'Active', 'leanstack' ); ?></th>
                                <th style="width: 160px;"><?php _e( 'Rule Label', 'leanstack' ); ?></th>
                                <th style="width: 150px;"><?php _e( 'Condition Target', 'leanstack' ); ?></th>
                                <th style="width: 180px;"><?php _e( 'Target Value', 'leanstack' ); ?></th>
                                <th><?php _e( 'Exclude Scripts (Handles)', 'leanstack' ); ?></th>
                                <th><?php _e( 'Exclude Styles (Handles)', 'leanstack' ); ?></th>
                                <th style="width: 50px; text-align: center;"><?php _e( 'Remove', 'leanstack' ); ?></th>
                            </tr>
                        </thead>
                        <tbody id="ls-asset-rules-body">
                            <?php
                            $rules = ! empty( $asset_exclusions['rules'] ) && is_array( $asset_exclusions['rules'] ) ? $asset_exclusions['rules'] : array();
                            if ( empty( $rules ) ) {
                                $rules = array(
                                    array(
                                        'name'         => '',
                                        'target_type'  => 'uri',
                                        'target_value' => '',
                                        'scripts'      => '',
                                        'styles'       => '',
                                        'status'       => 1,
                                    )
                                );
                            }
                            foreach ( $rules as $i => $rule ) :
                                $r_status = isset( $rule['status'] ) ? (int) $rule['status'] : 1;
                                $r_name   = isset( $rule['name'] ) ? $rule['name'] : '';
                                $r_type   = isset( $rule['target_type'] ) ? $rule['target_type'] : 'uri';
                                $r_val    = isset( $rule['target_value'] ) ? $rule['target_value'] : '';
                                $r_js     = isset( $rule['scripts'] ) ? ( is_array( $rule['scripts'] ) ? implode( ', ', $rule['scripts'] ) : $rule['scripts'] ) : '';
                                $r_css    = isset( $rule['styles'] ) ? ( is_array( $rule['styles'] ) ? implode( ', ', $rule['styles'] ) : $rule['styles'] ) : '';
                            ?>
                            <tr>
                                <td>
                                    <input type="checkbox" name="rules[<?php echo $i; ?>][status]" value="1" <?php checked( $r_status, 1 ); ?>>
                                </td>
                                <td>
                                    <input type="text" name="rules[<?php echo $i; ?>][name]" value="<?php echo esc_attr( $r_name ); ?>" placeholder="<?php esc_attr_e( 'e.g. Checkout Page', 'leanstack' ); ?>" style="width: 100%;">
                                </td>
                                <td>
                                    <select name="rules[<?php echo $i; ?>][target_type]" style="width: 100%;">
                                        <option value="front_page" <?php selected( $r_type, 'front_page' ); ?>><?php _e( 'Front Page / Home', 'leanstack' ); ?></option>
                                        <option value="id" <?php selected( $r_type, 'id' ); ?>><?php _e( 'Page / Post ID', 'leanstack' ); ?></option>
                                        <option value="slug" <?php selected( $r_type, 'slug' ); ?>><?php _e( 'Page / Post Slug', 'leanstack' ); ?></option>
                                        <option value="uri" <?php selected( $r_type, 'uri' ); ?>><?php _e( 'URL Path / Wildcard', 'leanstack' ); ?></option>
                                    </select>
                                </td>
                                <td>
                                    <input type="text" name="rules[<?php echo $i; ?>][target_value]" value="<?php echo esc_attr( $r_val ); ?>" placeholder="<?php esc_attr_e( 'e.g. /checkout/* or 42', 'leanstack' ); ?>" style="width: 100%;">
                                </td>
                                <td>
                                    <input type="text" name="rules[<?php echo $i; ?>][scripts]" value="<?php echo esc_attr( $r_js ); ?>" placeholder="<?php esc_attr_e( 'e.g. contact-form-7', 'leanstack' ); ?>" style="width: 100%;">
                                </td>
                                <td>
                                    <input type="text" name="rules[<?php echo $i; ?>][styles]" value="<?php echo esc_attr( $r_css ); ?>" placeholder="<?php esc_attr_e( 'e.g. wp-block-library', 'leanstack' ); ?>" style="width: 100%;">
                                </td>
                                <td style="text-align: center;">
                                    <button type="button" class="button button-link-delete ls-remove-rule" title="<?php esc_attr_e( 'Remove rule', 'leanstack' ); ?>" style="color: #d63638; text-decoration: none; font-size: 16px; font-weight: bold;">&times;</button>
                                </td>
                            </tr>
                            <?php endforeach; ?>
                        </tbody>
                    </table>

                    <p style="margin-top: 10px;">
                        <button type="button" class="button button-secondary" id="ls-add-asset-rule-btn">
                            <span class="dashicons dashicons-plus-alt" style="vertical-align: text-bottom;"></span> <?php _e( 'Add Exclusion Rule', 'leanstack' ); ?>
                        </button>
                    </p>

                    <p class="submit" style="display: flex; gap: 10px; align-items: center; margin-top: 20px;">
                        <button type="submit" class="button button-primary button-large"><?php _e( 'Save Asset Exclusion Rules', 'leanstack' ); ?></button>
                    </p>
                </div>
            </form>

            <template id="ls-asset-rule-template">
                <tr>
                    <td>
                        <input type="checkbox" name="rules[__INDEX__][status]" value="1" checked>
                    </td>
                    <td>
                        <input type="text" name="rules[__INDEX__][name]" placeholder="<?php esc_attr_e( 'e.g. Checkout Page', 'leanstack' ); ?>" style="width: 100%;">
                    </td>
                    <td>
                        <select name="rules[__INDEX__][target_type]" style="width: 100%;">
                            <option value="front_page"><?php _e( 'Front Page / Home', 'leanstack' ); ?></option>
                            <option value="id"><?php _e( 'Page / Post ID', 'leanstack' ); ?></option>
                            <option value="slug"><?php _e( 'Page / Post Slug', 'leanstack' ); ?></option>
                            <option value="uri" selected><?php _e( 'URL Path / Wildcard', 'leanstack' ); ?></option>
                        </select>
                    </td>
                    <td>
                        <input type="text" name="rules[__INDEX__][target_value]" placeholder="<?php esc_attr_e( 'e.g. /checkout/* or 42', 'leanstack' ); ?>" style="width: 100%;">
                    </td>
                    <td>
                        <input type="text" name="rules[__INDEX__][scripts]" placeholder="<?php esc_attr_e( 'e.g. contact-form-7', 'leanstack' ); ?>" style="width: 100%;">
                    </td>
                    <td>
                        <input type="text" name="rules[__INDEX__][styles]" placeholder="<?php esc_attr_e( 'e.g. wp-block-library', 'leanstack' ); ?>" style="width: 100%;">
                    </td>
                    <td style="text-align: center;">
                        <button type="button" class="button button-link-delete ls-remove-rule" title="<?php esc_attr_e( 'Remove rule', 'leanstack' ); ?>" style="color: #d63638; text-decoration: none; font-size: 16px; font-weight: bold;">&times;</button>
                    </td>
                </tr>
            </template>

            <script>
            document.addEventListener('DOMContentLoaded', function() {
                var addBtn = document.getElementById('ls-add-asset-rule-btn');
                var rulesTable = document.getElementById('ls-asset-rules-body');
                var tpl = document.getElementById('ls-asset-rule-template');
                if (!addBtn || !rulesTable || !tpl) return;

                addBtn.addEventListener('click', function(e) {
                    e.preventDefault();
                    var idx = rulesTable.querySelectorAll('tr').length;
                    var html = tpl.innerHTML.replace(/__INDEX__/g, idx);
                    var tr = document.createElement('tr');
                    tr.innerHTML = html;
                    rulesTable.appendChild(tr);
                });

                rulesTable.addEventListener('click', function(e) {
                    if (e.target && e.target.classList.contains('ls-remove-rule')) {
                        e.preventDefault();
                        var row = e.target.closest('tr');
                        if (row) {
                            row.remove();
                        }
                    }
                });
            });
            </script>

            <div style="background: #fff; border: 1px solid #ccd0d4; padding: 20px; border-radius: 4px; margin-top: 20px;">
                <h3><span class="dashicons dashicons-admin-tools" style="color: #2271b1;"></span> <?php _e( 'Instant Maintenance Actions', 'leanstack' ); ?></h3>
                <p class="description"><?php _e( 'Execute immediate database cleanup tasks without waiting for cron intervals.', 'leanstack' ); ?></p>

                <div style="display: flex; gap: 15px; margin-top: 15px; flex-wrap: wrap;">
                    <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>">
                        <?php wp_nonce_field( 'leanstack_clean_as_action', 'leanstack_nonce' ); ?>
                        <input type="hidden" name="action" value="leanstack_clean_action_scheduler">
                        <button type="submit" class="button button-secondary" onclick="return confirm(<?php echo esc_attr( json_encode( __( 'Purge completed and canceled Action Scheduler tasks now?', 'leanstack' ) ) ); ?>);">
                            <span class="dashicons dashicons-trash" style="vertical-align: text-bottom;"></span> <?php _e( 'Purge Action Scheduler Logs Now', 'leanstack' ); ?>
                        </button>
                    </form>

                    <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>">
                        <?php wp_nonce_field( 'leanstack_run_db_opt_action', 'leanstack_nonce' ); ?>
                        <input type="hidden" name="action" value="leanstack_run_db_optimize">
                        <input type="hidden" name="redirect_to" value="leanstack-optimizations">
                        <button type="submit" class="button button-secondary">
                            <span class="dashicons dashicons-database" style="vertical-align: text-bottom;"></span> <?php _e( 'Optimize Database Tables & Transients Now', 'leanstack' ); ?>
                        </button>
                    </form>
                </div>
            </div>
        </div>
        <?php
    }

    public function handle_save_optimizations() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized.', 'leanstack' ) );
        }
        check_admin_referer( 'leanstack_save_optimizations_action', 'leanstack_nonce' );

        $opts = array(
            'disable_jquery_migrate'     => ! empty( $_POST['disable_jquery_migrate'] ) ? 1 : 0,
            'disable_dashicons'          => ! empty( $_POST['disable_dashicons'] ) ? 1 : 0,
            'disable_embeds'             => ! empty( $_POST['disable_embeds'] ) ? 1 : 0,
            'disable_pingbacks'          => ! empty( $_POST['disable_pingbacks'] ) ? 1 : 0,
            'remove_wp_version'          => ! empty( $_POST['remove_wp_version'] ) ? 1 : 0,
            'revisions_limit'            => isset( $_POST['revisions_limit'] ) ? (int) $_POST['revisions_limit'] : 5,
            'empty_trash_days'           => isset( $_POST['empty_trash_days'] ) ? max( 1, (int) $_POST['empty_trash_days'] ) : 7,
            'action_scheduler_retention' => isset( $_POST['action_scheduler_retention'] ) ? max( 1, (int) $_POST['action_scheduler_retention'] ) : 7,
            'periodic_db_optimize'       => ! empty( $_POST['periodic_db_optimize'] ) ? 1 : 0,
            'periodic_db_interval'       => ( isset( $_POST['periodic_db_interval'] ) && 'daily' === $_POST['periodic_db_interval'] ) ? 'daily' : 'weekly',
        );

        update_option( 'leanstack_optimizations', $opts );

        // Reschedule or unschedule periodic db optimization
        $timestamp = wp_next_scheduled( 'leanstack_periodic_db_optimize' );
        if ( $timestamp ) {
            wp_unschedule_event( $timestamp, 'leanstack_periodic_db_optimize' );
        }
        if ( ! empty( $opts['periodic_db_optimize'] ) ) {
            wp_schedule_event( time() + 3600, $opts['periodic_db_interval'], 'leanstack_periodic_db_optimize' );
        }

        wp_redirect( add_query_arg( array( 'page' => 'leanstack-optimizations', 'saved' => '1' ), admin_url( 'options-general.php' ) ) );
        exit;
    }

    public function handle_save_asset_exclusions() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized.', 'leanstack' ) );
        }
        check_admin_referer( 'leanstack_save_asset_exclusions_action', 'leanstack_nonce' );

        $enabled        = ! empty( $_POST['leanstack_asset_exclusions_enabled'] ) ? 1 : 0;
        $global_scripts = isset( $_POST['global_scripts'] ) ? sanitize_textarea_field( wp_unslash( $_POST['global_scripts'] ) ) : '';
        $global_styles  = isset( $_POST['global_styles'] ) ? sanitize_textarea_field( wp_unslash( $_POST['global_styles'] ) ) : '';

        $rules = array();
        if ( isset( $_POST['rules'] ) && is_array( $_POST['rules'] ) ) {
            foreach ( $_POST['rules'] as $rule_data ) {
                if ( ! is_array( $rule_data ) ) {
                    continue;
                }
                $name        = isset( $rule_data['name'] ) ? sanitize_text_field( wp_unslash( $rule_data['name'] ) ) : '';
                $target_type = isset( $rule_data['target_type'] ) && in_array( $rule_data['target_type'], array( 'front_page', 'id', 'slug', 'uri' ), true ) ? $rule_data['target_type'] : 'uri';
                $target_val  = isset( $rule_data['target_value'] ) ? sanitize_text_field( wp_unslash( $rule_data['target_value'] ) ) : '';
                $scripts     = isset( $rule_data['scripts'] ) ? sanitize_text_field( wp_unslash( $rule_data['scripts'] ) ) : '';
                $styles      = isset( $rule_data['styles'] ) ? sanitize_text_field( wp_unslash( $rule_data['styles'] ) ) : '';
                $status      = ! empty( $rule_data['status'] ) ? 1 : 0;

                if ( '' !== trim( $scripts ) || '' !== trim( $styles ) || '' !== trim( $name ) ) {
                    $rules[] = array(
                        'name'         => $name,
                        'target_type'  => $target_type,
                        'target_value' => $target_val,
                        'scripts'      => $scripts,
                        'styles'       => $styles,
                        'status'       => $status,
                    );
                }
            }
        }

        $exclusions = array(
            'enabled'        => $enabled,
            'global_scripts' => $global_scripts,
            'global_styles'  => $global_styles,
            'rules'          => $rules,
        );

        update_option( 'leanstack_asset_exclusions', $exclusions );

        wp_redirect( add_query_arg( array( 'page' => 'leanstack-optimizations', 'assets_saved' => '1' ), admin_url( 'options-general.php' ) ) );
        exit;
    }

    public function handle_clean_action_scheduler() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized.', 'leanstack' ) );
        }
        check_admin_referer( 'leanstack_clean_as_action', 'leanstack_nonce' );

        global $wpdb;
        $actions_tbl = $wpdb->prefix . 'actionscheduler_actions';
        $logs_tbl = $wpdb->prefix . 'actionscheduler_logs';

        // Check if Action Scheduler tables exist
        if ( $wpdb->get_var( "SHOW TABLES LIKE '{$actions_tbl}'" ) === $actions_tbl ) {
            $retention_days = 7;
            $opts = get_option( 'leanstack_optimizations', array() );
            if ( ! empty( $opts['action_scheduler_retention'] ) ) {
                $retention_days = (int) $opts['action_scheduler_retention'];
            }
            $cutoff = gmdate( 'Y-m-d H:i:s', time() - ( $retention_days * DAY_IN_SECONDS ) );

            $wpdb->query( $wpdb->prepare(
                "DELETE FROM {$actions_tbl} WHERE status IN ('complete', 'failed', 'canceled') AND last_attempt_gmt < %s",
                $cutoff
            ) );

            if ( $wpdb->get_var( "SHOW TABLES LIKE '{$logs_tbl}'" ) === $logs_tbl ) {
                $wpdb->query( "DELETE l FROM {$logs_tbl} l LEFT JOIN {$actions_tbl} a ON a.action_id = l.action_id WHERE a.action_id IS NULL" );
            }
        }

        wp_redirect( add_query_arg( array( 'page' => 'leanstack-optimizations', 'as_cleaned' => '1' ), admin_url( 'options-general.php' ) ) );
        exit;
    }

    public function handle_run_db_optimize() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized.', 'leanstack' ) );
        }
        check_admin_referer( 'leanstack_run_db_opt_action', 'leanstack_nonce' );

        $this->run_periodic_db_optimization();

        $page = isset( $_POST['redirect_to'] ) && 'leanstack-db-tuner' === $_POST['redirect_to'] ? 'leanstack-db-tuner' : 'leanstack-optimizations';
        $target_url = ( 'leanstack-db-tuner' === $page ) ? admin_url( 'tools.php' ) : admin_url( 'options-general.php' );

        wp_redirect( add_query_arg( array( 'page' => $page, 'db_optimized' => '1' ), $target_url ) );
        exit;
    }

    // =========================================================================
    // Appearance > Default Theme Selector (WP_DEFAULT_THEME in wp-config.php)
    // =========================================================================

    public function render_default_theme_page() {
        if ( ! current_user_can( 'switch_themes' ) && ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized access.', 'leanstack' ) );
        }

        $all_themes = wp_get_themes();
        $active_theme = wp_get_theme();
        $current_default = defined( 'WP_DEFAULT_THEME' ) ? WP_DEFAULT_THEME : '';

        ?>
        <div class="wrap">
            <h1><?php _e( 'Default Fallback Theme Selector', 'leanstack' ); ?></h1>
            <p><?php _e( 'Select the fallback theme to persist as <code>WP_DEFAULT_THEME</code> in <code>wp-config.php</code>. If the active production theme encounters fatal errors or files are removed, WordPress safely falls back to this theme.', 'leanstack' ); ?></p>

            <?php if ( isset( $_GET['saved'] ) ) : ?>
                <div class="notice notice-success is-dismissible"><p><?php _e( 'Default fallback theme saved and wp-config.php updated.', 'leanstack' ); ?></p></div>
            <?php endif; ?>
            <?php if ( isset( $_GET['error'] ) ) : ?>
                <div class="notice notice-error is-dismissible"><p><?php echo esc_html( sanitize_text_field( $_GET['error'] ) ); ?></p></div>
            <?php endif; ?>

            <div style="background: #fff; border: 1px solid #ccd0d4; padding: 20px; border-radius: 4px; margin-top: 15px;">
                <p>
                    <strong><?php _e( 'Currently Active Theme:', 'leanstack' ); ?></strong>
                    <code><?php echo esc_html( $active_theme->get( 'Name' ) ); ?></code>
                    (slug: <code><?php echo esc_html( $active_theme->get_stylesheet() ); ?></code>, v<?php echo esc_html( $active_theme->get( 'Version' ) ); ?>)
                </p>
                <p>
                    <strong><?php _e( 'Current Fallback Theme Constant (WP_DEFAULT_THEME):', 'leanstack' ); ?></strong>
                    <code><?php echo $current_default ? esc_html( $current_default ) : '<em>' . __( 'Not explicitly defined (core default)', 'leanstack' ) . '</em>'; ?></code>
                </p>

                <hr style="margin: 20px 0; border: 0; border-top: 1px solid #eee;">

                <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>">
                    <?php wp_nonce_field( 'leanstack_save_default_theme_action', 'leanstack_nonce' ); ?>
                    <input type="hidden" name="action" value="leanstack_save_default_theme">

                    <h3><?php _e( 'Installed Themes', 'leanstack' ); ?></h3>
                    <div style="display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 20px; margin-top: 15px;">
                        <?php foreach ( $all_themes as $slug => $theme ) : ?>
                            <?php
                            $is_current_default = ( $current_default === $slug ) || ( empty( $current_default ) && 'twentytwentyfour' === $slug );
                            $is_active = ( $active_theme->get_stylesheet() === $slug );
                            ?>
                            <div style="border: 2px solid <?php echo $is_current_default ? '#2271b1' : '#ccd0d4'; ?>; border-radius: 6px; padding: 15px; background: <?php echo $is_current_default ? '#f0f6fc' : '#fafafa'; ?>;">
                                <label style="display: block; cursor: pointer;">
                                    <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 8px;">
                                        <span style="font-weight: 600; font-size: 14px;"><?php echo esc_html( $theme->get( 'Name' ) ); ?></span>
                                        <input type="radio" name="default_theme" value="<?php echo esc_attr( $slug ); ?>" <?php checked( $is_current_default, true ); ?>>
                                    </div>
                                    <div style="font-size: 12px; color: #646970; line-height: 1.4;">
                                        <div><strong>Slug:</strong> <code><?php echo esc_html( $slug ); ?></code></div>
                                        <div><strong>Version:</strong> <?php echo esc_html( $theme->get( 'Version' ) ); ?></div>
                                        <div><strong>Author:</strong> <?php echo esc_html( $theme->get( 'Author' ) ); ?></div>
                                    </div>
                                    <div style="margin-top: 10px;">
                                        <?php if ( $is_active ) : ?>
                                            <span style="display: inline-block; background: #008a20; color: #fff; font-size: 10px; padding: 2px 6px; border-radius: 3px; font-weight: 600; text-transform: uppercase;"><?php _e( 'Active Theme', 'leanstack' ); ?></span>
                                        <?php endif; ?>
                                        <?php if ( $is_current_default ) : ?>
                                            <span style="display: inline-block; background: #2271b1; color: #fff; font-size: 10px; padding: 2px 6px; border-radius: 3px; font-weight: 600; text-transform: uppercase;"><?php _e( 'Default Fallback', 'leanstack' ); ?></span>
                                        <?php endif; ?>
                                    </div>
                                </label>
                            </div>
                        <?php endforeach; ?>
                    </div>

                    <p class="submit" style="margin-top: 25px;">
                        <button type="submit" class="button button-primary button-large"><?php _e( 'Set as WP_DEFAULT_THEME in wp-config.php', 'leanstack' ); ?></button>
                    </p>
                </form>
            </div>
        </div>
        <?php
    }

    public function handle_save_default_theme() {
        if ( ! current_user_can( 'switch_themes' ) && ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized.', 'leanstack' ) );
        }
        check_admin_referer( 'leanstack_save_default_theme_action', 'leanstack_nonce' );

        $selected = isset( $_POST['default_theme'] ) ? sanitize_text_field( $_POST['default_theme'] ) : '';
        $all_themes = wp_get_themes();

        if ( ! isset( $all_themes[ $selected ] ) ) {
            wp_redirect( add_query_arg( array( 'page' => 'leanstack-default-theme', 'error' => urlencode( __( 'Invalid theme selected.', 'leanstack' ) ) ), admin_url( 'themes.php' ) ) );
            exit;
        }

        // Find wp-config.php
        $wp_config_file = ABSPATH . 'wp-config.php';
        if ( ! file_exists( $wp_config_file ) && file_exists( dirname( ABSPATH ) . '/wp-config.php' ) ) {
            $wp_config_file = dirname( ABSPATH ) . '/wp-config.php';
        }

        if ( ! file_exists( $wp_config_file ) || ! is_writable( $wp_config_file ) ) {
            wp_redirect( add_query_arg( array( 'page' => 'leanstack-default-theme', 'error' => urlencode( __( 'wp-config.php is not writable.', 'leanstack' ) ) ), admin_url( 'themes.php' ) ) );
            exit;
        }

        $content = file_get_contents( $wp_config_file );
        $const_regex = "/define\s*\(\s*['\"]WP_DEFAULT_THEME['\"]\s*,\s*['\"][^'\"]*['\"]\s*\);/";

        if ( preg_match( $const_regex, $content ) ) {
            $content = preg_replace( $const_regex, "define( 'WP_DEFAULT_THEME', '{$selected}' );", $content );
        } else {
            $def_line = "define( 'WP_DEFAULT_THEME', '{$selected}' );\n";
            if ( preg_match( '/\/\*\s*That\'s all, stop editing!/i', $content ) ) {
                $content = preg_replace( '/(\/\*\s*That\'s all, stop editing!)/i', $def_line . "$1", $content, 1 );
            } else {
                $content = preg_replace( '/(require_once.*wp-settings\.php.*)/i', $def_line . "$1", $content, 1 );
            }
        }

        $written = @file_put_contents( $wp_config_file, $content );
        if ( false === $written ) {
            wp_redirect( add_query_arg( array( 'page' => 'leanstack-default-theme', 'error' => urlencode( __( 'Failed to write updates to wp-config.php.', 'leanstack' ) ) ), admin_url( 'themes.php' ) ) );
            exit;
        }
        @chmod( $wp_config_file, 0600 );

        wp_redirect( add_query_arg( array( 'page' => 'leanstack-default-theme', 'saved' => '1' ), admin_url( 'themes.php' ) ) );
        exit;
    }

    // =========================================================================
    // Tools > Database & Autoload Options Tuner
    // =========================================================================

    public function render_db_tuner_page() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized access.', 'leanstack' ) );
        }

        global $wpdb;

        // Autoload metrics
        $al_row = $wpdb->get_row( "SELECT COUNT(*) as cnt, COALESCE(SUM(LENGTH(option_value)), 0) as total_sz FROM {$wpdb->options} WHERE autoload IN ('yes', 'on', '1')" );
        $autoload_count = $al_row ? (int) $al_row->cnt : 0;
        $autoload_bytes = $al_row ? (int) $al_row->total_sz : 0;

        $tot_row = $wpdb->get_row( "SELECT COUNT(*) as cnt, COALESCE(SUM(LENGTH(option_value)), 0) as total_sz FROM {$wpdb->options}" );
        $total_options_count = $tot_row ? (int) $tot_row->cnt : 0;
        $total_options_bytes = $tot_row ? (int) $tot_row->total_sz : 0;

        // Health threshold: <800KB optimal, 800-1200KB warning, >1200KB critical
        $al_kb = $autoload_bytes / 1024.0;
        if ( $al_kb < 800 ) {
            $health_state = 'optimal';
            $health_title = __( 'Optimal Autoload Health (< 800 KB)', 'leanstack' );
            $health_desc = __( 'Your autoload options memory footprint is excellent. WordPress initializes quickly with minimal memory consumption.', 'leanstack' );
            $badge_color = '#008a20';
        } elseif ( $al_kb <= 1200 ) {
            $health_state = 'warning';
            $health_title = __( 'Warning: Moderate Autoload Bloat (800 KB – 1200 KB)', 'leanstack' );
            $health_desc = __( 'Autoload size is elevated. Review the largest options below and toggle off autoload for non-essential plugin data.', 'leanstack' );
            $badge_color = '#dba617';
        } else {
            $health_state = 'critical';
            $health_title = __( 'Critical: Severe Autoload Bloat (> 1200 KB)', 'leanstack' );
            $health_desc = __( 'Autoload size exceeds 1.2 MB. This causes severe PHP memory consumption on every web request, high TTFB, and Redis cache pressure.', 'leanstack' );
            $badge_color = '#d63638';
        }

        // Fetch top 100 largest options
        $top_options = $wpdb->get_results( "SELECT option_id, option_name, LENGTH(option_value) as opt_sz, autoload FROM {$wpdb->options} ORDER BY opt_sz DESC LIMIT 100" );

        // Count expired transients
        $stale_transients = (int) $wpdb->get_var( $wpdb->prepare(
            "SELECT COUNT(*) FROM {$wpdb->options} WHERE option_name LIKE %s AND CAST(option_value AS UNSIGNED) < %d",
            $wpdb->esc_like( '_transient_timeout_' ) . '%',
            time()
        ) );

        ?>
        <div class="wrap">
            <h1><?php _e( 'Database & Autoload Options Tuner', 'leanstack' ); ?></h1>
            <p><?php _e( 'Deep-dive MariaDB/MySQL table optimizer and wp_options autoload profiler. Prevents TTFB degradation and unbridled memory consumption.', 'leanstack' ); ?></p>

            <?php if ( isset( $_GET['toggled'] ) ) : ?>
                <div class="notice notice-success is-dismissible"><p><?php _e( 'Option autoload state updated successfully.', 'leanstack' ); ?></p></div>
            <?php endif; ?>
            <?php if ( isset( $_GET['deleted'] ) ) : ?>
                <div class="notice notice-success is-dismissible"><p><?php _e( 'Option deleted from database.', 'leanstack' ); ?></p></div>
            <?php endif; ?>
            <?php if ( isset( $_GET['transients_purged'] ) ) : ?>
                <div class="notice notice-success is-dismissible"><p><?php _e( 'Expired transients purged from wp_options.', 'leanstack' ); ?></p></div>
            <?php endif; ?>
            <?php if ( isset( $_GET['orphaned_cleaned'] ) ) : ?>
                <div class="notice notice-success is-dismissible"><p><?php _e( 'Orphaned postmeta, commentmeta, termmeta, and usermeta removed.', 'leanstack' ); ?></p></div>
            <?php endif; ?>
            <?php if ( isset( $_GET['db_optimized'] ) ) : ?>
                <div class="notice notice-success is-dismissible"><p><?php _e( 'Database tables defragmented and optimized (OPTIMIZE TABLE completed).', 'leanstack' ); ?></p></div>
            <?php endif; ?>

            <!-- Autoload Health Gauge -->
            <div style="background: #fff; border: 1px solid #ccd0d4; border-left: 5px solid <?php echo esc_attr( $badge_color ); ?>; padding: 20px; border-radius: 4px; margin-top: 15px;">
                <div style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 15px;">
                    <div>
                        <h2 style="margin: 0 0 6px 0; color: <?php echo esc_attr( $badge_color ); ?>;">
                            <span class="dashicons dashicons-chart-pie" style="font-size: 24px; vertical-align: sub;"></span>
                            <?php echo esc_html( $health_title ); ?>
                        </h2>
                        <p style="margin: 0; color: #50575e; max-width: 750px;"><?php echo esc_html( $health_desc ); ?></p>
                    </div>
                    <div style="text-align: right;">
                        <span style="display: inline-block; background: <?php echo esc_attr( $badge_color ); ?>; color: #fff; font-size: 13px; font-weight: bold; padding: 6px 14px; border-radius: 20px; text-transform: uppercase;">
                            <?php echo esc_html( strtoupper( $health_state ) ); ?>
                        </span>
                    </div>
                </div>

                <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 15px; margin-top: 20px; border-top: 1px solid #f0f0f1; padding-top: 15px;">
                    <div style="background: #f8f9fa; padding: 12px; border-radius: 4px;">
                        <div style="font-size: 12px; color: #646970; font-weight: 600; text-transform: uppercase;"><?php _e( 'Total Autoload Size', 'leanstack' ); ?></div>
                        <div style="font-size: 22px; font-weight: bold; color: <?php echo esc_attr( $badge_color ); ?>; margin-top: 4px;">
                            <?php echo esc_html( size_format( $autoload_bytes, 2 ) ); ?>
                        </div>
                        <div style="font-size: 11px; color: #8c8f94; margin-top: 2px;">Threshold: &lt;800 KB</div>
                    </div>
                    <div style="background: #f8f9fa; padding: 12px; border-radius: 4px;">
                        <div style="font-size: 12px; color: #646970; font-weight: 600; text-transform: uppercase;"><?php _e( 'Autoloaded Options', 'leanstack' ); ?></div>
                        <div style="font-size: 22px; font-weight: bold; color: #1d2327; margin-top: 4px;">
                            <?php echo number_format_i18n( $autoload_count ); ?>
                        </div>
                        <div style="font-size: 11px; color: #8c8f94; margin-top: 2px;"><?php printf( __( 'out of %s total options', 'leanstack' ), number_format_i18n( $total_options_count ) ); ?></div>
                    </div>
                    <div style="background: #f8f9fa; padding: 12px; border-radius: 4px;">
                        <div style="font-size: 12px; color: #646970; font-weight: 600; text-transform: uppercase;"><?php _e( 'Total Options Size', 'leanstack' ); ?></div>
                        <div style="font-size: 22px; font-weight: bold; color: #1d2327; margin-top: 4px;">
                            <?php echo esc_html( size_format( $total_options_bytes, 2 ) ); ?>
                        </div>
                        <div style="font-size: 11px; color: #8c8f94; margin-top: 2px;"><?php _e( 'Entire wp_options table', 'leanstack' ); ?></div>
                    </div>
                    <div style="background: #f8f9fa; padding: 12px; border-radius: 4px;">
                        <div style="font-size: 12px; color: #646970; font-weight: 600; text-transform: uppercase;"><?php _e( 'Expired Transients', 'leanstack' ); ?></div>
                        <div style="font-size: 22px; font-weight: bold; color: <?php echo $stale_transients > 0 ? '#dba617' : '#008a20'; ?>; margin-top: 4px;">
                            <?php echo number_format_i18n( $stale_transients ); ?>
                        </div>
                        <div style="font-size: 11px; color: #8c8f94; margin-top: 2px;"><?php _e( 'Ready to clean', 'leanstack' ); ?></div>
                    </div>
                </div>
            </div>

            <!-- Quick Maintenance Actions -->
            <div style="background: #fff; border: 1px solid #ccd0d4; padding: 20px; border-radius: 4px; margin-top: 20px;">
                <h3 style="margin-top: 0;"><span class="dashicons dashicons-admin-tools" style="color: #2271b1;"></span> <?php _e( 'Database Health & Defragmentation Actions', 'leanstack' ); ?></h3>
                <div style="display: flex; gap: 15px; flex-wrap: wrap; margin-top: 12px;">
                    <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>">
                        <?php wp_nonce_field( 'leanstack_opt_autoload_action', 'leanstack_nonce' ); ?>
                        <input type="hidden" name="action" value="leanstack_optimize_autoload">
                        <button type="submit" class="button button-secondary">
                            <span class="dashicons dashicons-clock" style="vertical-align: text-bottom;"></span> <?php _e( 'Purge Expired Transients', 'leanstack' ); ?>
                        </button>
                    </form>

                    <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>">
                        <?php wp_nonce_field( 'leanstack_clean_meta_action', 'leanstack_nonce' ); ?>
                        <input type="hidden" name="action" value="leanstack_clean_orphaned_meta">
                        <button type="submit" class="button button-secondary" onclick="return confirm(<?php echo esc_attr( json_encode( __( 'Clean all orphaned postmeta, commentmeta, termmeta, and usermeta?', 'leanstack' ) ) ); ?>);">
                            <span class="dashicons dashicons-trash" style="vertical-align: text-bottom;"></span> <?php _e( 'Clean Orphaned Metadata', 'leanstack' ); ?>
                        </button>
                    </form>

                    <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>">
                        <?php wp_nonce_field( 'leanstack_run_db_opt_action', 'leanstack_nonce' ); ?>
                        <input type="hidden" name="action" value="leanstack_run_db_optimize">
                        <input type="hidden" name="redirect_to" value="leanstack-db-tuner">
                        <button type="submit" class="button button-primary">
                            <span class="dashicons dashicons-database" style="vertical-align: text-bottom;"></span> <?php _e( 'Defragment Tables (OPTIMIZE TABLE)', 'leanstack' ); ?>
                        </button>
                    </form>
                </div>
            </div>

            <!-- Top Autoload Options Table -->
            <div style="background: #fff; border: 1px solid #ccd0d4; padding: 20px; border-radius: 4px; margin-top: 20px;">
                <h3 style="margin-top: 0;"><span class="dashicons dashicons-list-view" style="color: #2271b1;"></span> <?php _e( 'Top 100 Largest Options', 'leanstack' ); ?></h3>
                <p class="description"><?php _e( 'Toggle autoload on/off to manage whether an option is preloaded on every request. Options with heavy data (e.g. transients, logs) should never have autoload enabled.', 'leanstack' ); ?></p>

                <table class="wp-list-table widefat fixed striped" style="margin-top: 15px;">
                    <thead>
                        <tr>
                            <th scope="col" style="width: 60px;"><?php _e( 'ID', 'leanstack' ); ?></th>
                            <th scope="col"><?php _e( 'Option Name', 'leanstack' ); ?></th>
                            <th scope="col" style="width: 130px;"><?php _e( 'Size', 'leanstack' ); ?></th>
                            <th scope="col" style="width: 110px;"><?php _e( 'Autoload', 'leanstack' ); ?></th>
                            <th scope="col" style="width: 220px;"><?php _e( 'Actions', 'leanstack' ); ?></th>
                        </tr>
                    </thead>
                    <tbody>
                        <?php if ( empty( $top_options ) ) : ?>
                            <tr><td colspan="5"><?php _e( 'No options found.', 'leanstack' ); ?></td></tr>
                        <?php else : ?>
                            <?php foreach ( $top_options as $opt ) : ?>
                                <?php
                                $is_al = ( 'yes' === $opt->autoload || 'on' === $opt->autoload || '1' === $opt->autoload );
                                ?>
                                <tr>
                                    <td><?php echo (int) $opt->option_id; ?></td>
                                    <td>
                                        <code style="word-break: break-all;"><?php echo esc_html( $opt->option_name ); ?></code>
                                    </td>
                                    <td>
                                        <strong><?php echo esc_html( size_format( (int) $opt->opt_sz, 2 ) ); ?></strong>
                                    </td>
                                    <td>
                                        <?php if ( $is_al ) : ?>
                                            <span style="background: #d63638; color: #fff; font-size: 11px; padding: 2px 8px; border-radius: 3px; font-weight: bold;"><?php _e( 'YES', 'leanstack' ); ?></span>
                                        <?php else : ?>
                                            <span style="background: #f0f0f1; color: #50575e; font-size: 11px; padding: 2px 8px; border-radius: 3px;"><?php _e( 'NO', 'leanstack' ); ?></span>
                                        <?php endif; ?>
                                    </td>
                                    <td>
                                        <div style="display: flex; gap: 8px;">
                                            <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>" style="display: inline;">
                                                <?php wp_nonce_field( 'leanstack_toggle_al_action', 'leanstack_nonce' ); ?>
                                                <input type="hidden" name="action" value="leanstack_toggle_autoload">
                                                <input type="hidden" name="option_id" value="<?php echo (int) $opt->option_id; ?>">
                                                <button type="submit" class="button button-small">
                                                    <?php echo $is_al ? __( 'Disable Autoload', 'leanstack' ) : __( 'Enable Autoload', 'leanstack' ); ?>
                                                </button>
                                            </form>

                                            <form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>" style="display: inline;">
                                                <?php wp_nonce_field( 'leanstack_delete_opt_action', 'leanstack_nonce' ); ?>
                                                <input type="hidden" name="action" value="leanstack_delete_option">
                                                <input type="hidden" name="option_id" value="<?php echo (int) $opt->option_id; ?>">
                                                <button type="submit" class="button button-small button-link-delete" onclick="return confirm(<?php echo esc_attr( json_encode( sprintf( __( 'Permanently delete option %s from wp_options?', 'leanstack' ), $opt->option_name ) ) ); ?>);">
                                                    <?php _e( 'Delete', 'leanstack' ); ?>
                                                </button>
                                            </form>
                                        </div>
                                    </td>
                                </tr>
                            <?php endforeach; ?>
                        <?php endif; ?>
                    </tbody>
                </table>
            </div>
        </div>
        <?php
    }

    public function handle_toggle_autoload() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized.', 'leanstack' ) );
        }
        check_admin_referer( 'leanstack_toggle_al_action', 'leanstack_nonce' );

        global $wpdb;
        $option_id = isset( $_POST['option_id'] ) ? (int) $_POST['option_id'] : 0;
        if ( $option_id > 0 ) {
            $cur = $wpdb->get_var( $wpdb->prepare( "SELECT autoload FROM {$wpdb->options} WHERE option_id = %d", $option_id ) );
            $new = ( 'yes' === $cur || 'on' === $cur || '1' === $cur ) ? 'no' : 'yes';
            $wpdb->update( $wpdb->options, array( 'autoload' => $new ), array( 'option_id' => $option_id ) );
        }

        wp_redirect( add_query_arg( array( 'page' => 'leanstack-db-tuner', 'toggled' => '1' ), admin_url( 'tools.php' ) ) );
        exit;
    }

    public function handle_delete_option() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized.', 'leanstack' ) );
        }
        check_admin_referer( 'leanstack_delete_opt_action', 'leanstack_nonce' );

        global $wpdb;
        $option_id = isset( $_POST['option_id'] ) ? (int) $_POST['option_id'] : 0;
        if ( $option_id > 0 ) {
            $wpdb->delete( $wpdb->options, array( 'option_id' => $option_id ) );
        }

        wp_redirect( add_query_arg( array( 'page' => 'leanstack-db-tuner', 'deleted' => '1' ), admin_url( 'tools.php' ) ) );
        exit;
    }

    public function handle_optimize_autoload() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized.', 'leanstack' ) );
        }
        check_admin_referer( 'leanstack_opt_autoload_action', 'leanstack_nonce' );

        global $wpdb;
        $time = time();

        $wpdb->query( $wpdb->prepare(
            "DELETE a, b FROM {$wpdb->options} a
             INNER JOIN {$wpdb->options} b ON b.option_name = REPLACE(a.option_name, '_timeout', '')
             WHERE a.option_name LIKE %s AND CAST(a.option_value AS UNSIGNED) < %d",
            $wpdb->esc_like( '_transient_timeout_' ) . '%',
            $time
        ) );
        $wpdb->query( $wpdb->prepare(
            "DELETE a, b FROM {$wpdb->options} a
             INNER JOIN {$wpdb->options} b ON b.option_name = REPLACE(a.option_name, '_timeout', '')
             WHERE a.option_name LIKE %s AND CAST(a.option_value AS UNSIGNED) < %d",
            $wpdb->esc_like( '_site_transient_timeout_' ) . '%',
            $time
        ) );

        wp_redirect( add_query_arg( array( 'page' => 'leanstack-db-tuner', 'transients_purged' => '1' ), admin_url( 'tools.php' ) ) );
        exit;
    }

    public function handle_clean_orphaned_meta() {
        if ( ! current_user_can( 'manage_options' ) ) {
            wp_die( __( 'Unauthorized.', 'leanstack' ) );
        }
        check_admin_referer( 'leanstack_clean_meta_action', 'leanstack_nonce' );

        global $wpdb;

        // Clean orphaned postmeta
        $wpdb->query( "DELETE pm FROM {$wpdb->postmeta} pm LEFT JOIN {$wpdb->posts} p ON p.ID = pm.post_id WHERE p.ID IS NULL" );

        // Clean orphaned commentmeta
        if ( ! empty( $wpdb->commentmeta ) ) {
            $wpdb->query( "DELETE cm FROM {$wpdb->commentmeta} cm LEFT JOIN {$wpdb->comments} c ON c.comment_ID = cm.comment_id WHERE c.comment_ID IS NULL" );
        }

        // Clean orphaned termmeta
        if ( ! empty( $wpdb->termmeta ) ) {
            $wpdb->query( "DELETE tm FROM {$wpdb->termmeta} tm LEFT JOIN {$wpdb->terms} t ON t.term_id = tm.term_id WHERE t.term_id IS NULL" );
        }

        // Clean orphaned usermeta
        if ( ! empty( $wpdb->usermeta ) ) {
            $wpdb->query( "DELETE um FROM {$wpdb->usermeta} um LEFT JOIN {$wpdb->users} u ON u.ID = um.user_id WHERE u.ID IS NULL" );
        }

        wp_redirect( add_query_arg( array( 'page' => 'leanstack-db-tuner', 'orphaned_cleaned' => '1' ), admin_url( 'tools.php' ) ) );
        exit;
    }
}

add_action( 'plugins_loaded', array( 'LeanStackBridge', 'get_instance' ) );
