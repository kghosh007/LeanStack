<?php
/** Exercise the real MU file with temporary cache entries and a synthetic CDN response. */
declare(strict_types=1);

define( 'ABSPATH', __DIR__ );
$hooks = array();
$zone = '';
$token = '';
$calls = array();
$ack = false;

/** Capture hook registration without loading a WordPress installation. */
function add_action( string $name, callable $handler, int $priority = 10, int $args = 1 ): void {
    global $hooks;
    $hooks[ $name ] = $handler;
}

/** Return the synthetic site option requested by the plugin. */
function get_option( string $name, string $default = '' ): string {
    global $zone, $token;
    return array( 'leanstack_cf_zone_id' => $zone, 'leanstack_cf_api_token' => $token )[ $name ] ?? $default;
}

/** Encode the outgoing payload using the WordPress return contract. */
function wp_json_encode( mixed $value ): string|false {
    return json_encode( $value );
}

/**
 * Capture the request and return a synthetic provider acknowledgement.
 * @param array<string, mixed> $options Request body and headers.
 * @return array{body: string} Synthetic JSON response.
 */
function wp_remote_post( string $url, array $options ): array {
    global $calls, $ack;
    $calls[] = array( $url, $options );
    return array( 'body' => $ack ? '{"success":true}' : '{"success":false}' );
}

/** The synthetic provider always returns a response object. */
function is_wp_error( mixed $value ): bool {
    return false;
}

/** Both accepted and logically rejected fixture requests have HTTP status 200. */
function wp_remote_retrieve_response_code( mixed $response ): int {
    return 200;
}

/** Read the synthetic response body. @param array{body: string} $response Provider response. */
function wp_remote_retrieve_body( array $response ): string {
    return $response['body'];
}

/** Fail the CLI fixture independently of the runtime assertion configuration. */
function expect( bool $condition, string $reason ): void {
    if ( ! $condition ) {
        throw new RuntimeException( $reason );
    }
}

require $argv[1];
$hooks['plugins_loaded']();
expect( isset( $hooks['save_post'], $hooks['before_delete_post'], $hooks['woocommerce_product_set_stock'] ), 'missing edit hooks' );

$host = 'one.example.test';
$cache = $argv[2];
foreach ( array( '', 'ls-v2:' ) as $prefix ) {
    foreach ( array( '/post', '/post/' ) as $path ) {
        $key = md5( $prefix . 'httpsGET' . $host . $path );
        $dir = $cache . '/' . substr( $key, -1 ) . '/' . substr( $key, -3, 2 );
        if ( ! is_dir( $dir ) ) {
            mkdir( $dir, 0700, true );
        }
        file_put_contents( $dir . '/' . $key, 'cached response' );
    }
}
file_put_contents( $cache . '/neighbor', 'keep' );
expect( LeanStack\PageCache\evict( $cache, $host, '/post/' ), 'origin purge failed' );
expect( array() === glob( $cache . '/*/*/*' ), 'a matching stale entry survived' );
expect( 'keep' === file_get_contents( $cache . '/neighbor' ), 'unrelated file changed' );
$urls = array( 'https://' . $host . '/post/' );
expect( LeanStack\PageCache\purge_edge( $urls ) && ! $calls, 'disabled CDN sent a request' );
$zone = str_repeat( 'a', 32 );
$token = 'fixture';
expect( ! LeanStack\PageCache\purge_edge( $urls ), 'HTTP success concealed a provider rejection' );
$ack = true;
expect( LeanStack\PageCache\purge_edge( $urls ), 'provider acceptance lost' );
expect( array( 'files' => $urls ) === json_decode( $calls[1][1]['body'], true ), 'wrong scoped URL list' );
expect( 0 === $calls[1][1]['redirection'], 'credential-bearing request permits redirects' );

/** Stand-in used only to verify the overlap with the archived MU release. */
class PreviousBridge {}
class_alias( PreviousBridge::class, 'LeanStackBridge' );
$hooks = array();
LeanStack\PageCache\register();
expect( array() === $hooks, 'both publishers registered on the old generation' );
