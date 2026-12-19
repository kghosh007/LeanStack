<?php
/** Exercise tenant cache and relay files with no network or system mail. */
if ( ! isset( $argv[1], $argv[2] ) || ! mkdir( $argv[1] . '/' . $argv[2], 0700 ) ) {
    throw new RuntimeException( 'Expected an unused fixture home' );
}
$home = $argv[1] . '/' . $argv[2];
define( 'ABSPATH', $home . '/htdocs/' );
define( 'WP_CONTENT_DIR', ABSPATH . 'wp-content' );
define( 'DB_NAME', 'first' );
define( 'AUTH_SALT', 'fixture' );

function add_action( ...$args ) {}
function add_filter( $name, $callback ) { $GLOBALS['hooks'][ $name ] = $callback; }
function get_option( $name ) { return 'admin@example.test'; }
function sanitize_text_field( $value ) { return trim( $value ); }
function is_email( $value ) { return filter_var( $value, FILTER_VALIDATE_EMAIL ); }
function check_tenant( $condition, $label ) {
    if ( ! $condition ) {
        throw new RuntimeException( $label );
    }
}

$templates = dirname( __DIR__, 2 ) . '/core/templates/';
require $templates . 'leanstack-apcu.php.tpl';
require $templates . 'leanstack-smtp.php.tpl';
$cache = LeanStackAPCu::get_instance();
if ( function_exists( 'apcu_enabled' ) && apcu_enabled() ) {
    $neighbor = 'ls_' . md5( AUTH_SALT . 'second' ) . ':frag:shared';
    apcu_store( $neighbor, 'neighbor' );
    check_tenant( false === leanstack_apcu_get( 'shared' ), 'Foreign hit' );
    check_tenant( leanstack_apcu_set( 'shared', 'local' ) && 'local' === leanstack_apcu_get( 'shared' ), 'Fragment' );
    $cache->set_transient( 'shared', 0, 10 );
    $cache->set_site_transient( 'shared', 'site', 10 );
    check_tenant( 0 === $cache->get_transient( false, 'shared' ), 'Falsey hit' );
    check_tenant( 'prior' === $cache->get_transient( 'prior', 'shared' ), 'Earlier filter lost' );
    $cache->delete_transient( 'shared' );
    check_tenant( false === $cache->get_transient( false, 'shared' ), 'Stale transient' );
    check_tenant( 'site' === $cache->handle_pre_site_transient( false, 'shared' ), 'Network transient lost' );
    $cache->cache_alloptions( array( 'cron' => 'private', 'site' => 'local' ) );
    check_tenant( array( 'site' => 'local' ) === $cache->get_alloptions(), 'Cached cron' );
    check_tenant( $cache->flush_tenant_cache() > 0 && false === leanstack_apcu_get( 'shared' ), 'Flush' );
    check_tenant( 'neighbor' === apcu_fetch( $neighbor ), 'Neighbor flushed' );
} else {
    check_tenant( ! $cache->is_enabled() && ! leanstack_apcu_set( 'shared', 'local' ), 'Disabled write' );
    check_tenant( 'prior' === $cache->get_alloptions( 'prior' ), 'Disabled filter' );
}

putenv( 'SMTP_HOST=relay.example.test' );
if ( 'defaults' === $argv[2] ) {
    putenv( 'SMTP_PORT=' );
    putenv( 'SMTP_SECURE=' );
    $settings = leanstack_get_smtp_config();
    check_tenant( $settings['enabled'] && 587 === $settings['port'] && 'tls' === $settings['encryption'], 'SMTP defaults' );
    echo 'OK';
    exit;
}
$file = $home . '/.msmtprc';
$cfg = array( 'enabled' => true, 'host' => 'relay.example.test', 'port' => 587, 'auth' => true,
    'user' => 'shop', 'pass' => 'fixture', 'encryption' => 'tls' );
check_tenant( leanstack_sync_msmtprc( $cfg ), 'Valid relay rejected' );
$before = file_get_contents( $file );
check_tenant( 0600 === ( fileperms( $file ) & 0777 ) && str_contains( $before, 'tls_starttls   on' ), 'Private TLS relay' );
foreach ( array( 'port' => '587junk', 'encryption' => 'unknown', 'pass' => "bad\nline", 'host' => array() ) as $key => $value ) {
    check_tenant( ! leanstack_sync_msmtprc( array( $key => $value ) + $cfg ), 'Accepted invalid ' . $key );
    check_tenant( $before === file_get_contents( $file ), 'Overwrote working relay' );
}
putenv( 'SMTP_PORT=65536' );
check_tenant( false === $GLOBALS['hooks']['pre_wp_mail']( null ), 'Invalid transport fallback' );
check_tenant( true === $GLOBALS['hooks']['pre_wp_mail']( true ), 'Earlier mail result lost' );
check_tenant( ! leanstack_sync_msmtprc() && $before === file_get_contents( $file ), 'Bad settings replaced relay' );
unlink( $file );
symlink( $home . '/other', $file );
check_tenant( ! leanstack_sync_msmtprc( $cfg ) && ! file_exists( $home . '/other' ), 'Followed link' );
unlink( $file );
echo 'OK';
