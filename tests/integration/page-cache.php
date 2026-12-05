<?php
/** Exercise the real MU file with temporary cache entries and a synthetic CDN response. */
declare(strict_types=1);

define( 'ABSPATH', __DIR__ );
$hooks = array();
$zone = '';
$token = '';
$calls = array();
$ack = false;
$origin_calls = array();
$origin_status = 200;
$posts = array();

/** Capture hook registration without loading a WordPress installation. */
function add_action( string $name, callable $handler, int $priority = 10, int $args = 1 ): void {
    global $hooks;
    $hooks[ $name ] = $handler;
}

/** Return the synthetic site option requested by the plugin. */
function get_option( string $name, string $default = '' ): string {
    global $zone, $token;
    return array( 'leanstack_cf_zone_id' => $zone, 'leanstack_cf_api_token' => $token, 'page_for_posts' => '9' )[ $name ] ?? $default;
}

function get_post( int $id ): ?object {
    global $posts;
    return $posts[ $id ] ?? null;
}
function is_post_publicly_viewable( object $post ): bool {
    return 'publish' === $post->post_status && in_array( $post->post_type, array( 'post', 'product', 'page' ), true );
}
function home_url( string $path ): string { return 'https://one.example.test' . $path; }
function get_permalink( int $id ): string { return home_url( '/' . $id . '/' ); }
function wp_get_post_parent_id( int $id ): int { return get_post( $id )->post_parent ?? 0; }
function get_post_type_archive_link( string $type ): string { return home_url( '/' . $type . '/' ); }
class WC_Product {
    public function __construct( private int $id ) {}
    public function get_id(): int { return $this->id; }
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

/** Record only synthetic loopback requests and expose the selected worker status.
 * @param array<string, mixed> $options WordPress HTTP arguments.
 * @return array{status: int} Synthetic origin response.
 */
function wp_remote_get( string $url, array $options ): array {
    global $origin_calls, $origin_status;
    $origin_calls[] = array( $url, $options );
    return array( 'status' => $origin_status );
}

/** Return the configured origin status or HTTP 200 for the synthetic CDN. */
function wp_remote_retrieve_response_code( mixed $response ): int {
    return $response['status'] ?? 200;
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

foreach ( array( 'shop_order_placehold' => 'draft', 'shop_order' => 'wc-pending', 'shop_order_refund' => 'publish',
                 'revision' => 'inherit', 'post' => 'draft' ) as $type => $status ) {
    $posts[3] = (object) array( 'post_type' => $type, 'post_status' => $status, 'post_parent' => 0 );
    foreach ( array( 'pre_post_update', 'save_post', 'before_delete_post' ) as $hook ) {
        $hooks[ $hook ]( 3 );
    }
    unset( $posts[3] );
    if ( isset( $hooks['deleted_post'] ) ) {
        $hooks['deleted_post']( 3 );
    }
    expect( array() === LeanStack\PageCache\Pending::$urls, "$type queued public pages" );
}
$posts[3] = (object) array( 'post_type' => 'post', 'post_status' => 'publish', 'post_parent' => 0 );
foreach ( array( 'pre_post_update', 'save_post', 'before_delete_post' ) as $hook ) {
    $hooks[ $hook ]( 3 );
    expect( isset( LeanStack\PageCache\Pending::$urls[ get_permalink( 3 ) ],
        LeanStack\PageCache\Pending::$urls[ home_url( '/' ) ], LeanStack\PageCache\Pending::$urls[ get_permalink( 9 ) ] ),
        "$hook missed public content" );
    // pre_post_update sees the published version before WordPress makes it private.
    $posts[3]->post_status = 'private';
    $hooks['save_post']( 3 );
    expect( 3 === count( LeanStack\PageCache\Pending::$urls ), 'transition lost public URLs' );
    $posts[3]->post_status = 'publish';
    LeanStack\PageCache\Pending::$urls = array();
}
$posts[4] = (object) array( 'post_type' => 'product', 'post_status' => 'publish', 'post_parent' => 0 );
$posts[5] = (object) array( 'post_type' => 'product_variation', 'post_status' => 'publish', 'post_parent' => 4 );
foreach ( array( 'woocommerce_update_product' => 4, 'woocommerce_update_product_variation' => 5,
                 'woocommerce_product_set_stock' => new WC_Product( 4 ), 'woocommerce_variation_set_stock' => new WC_Product( 5 ) ) as $hook => $argument ) {
    $hooks[ $hook ]( $argument );
    expect( isset( LeanStack\PageCache\Pending::$urls[ get_permalink( 4 ) ],
        LeanStack\PageCache\Pending::$urls[ get_post_type_archive_link( 'product' ) ] ), "$hook missed product or shop" );
    LeanStack\PageCache\Pending::$urls = array();
}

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
$key = md5( 'ls-v2:httpsGET' . $host . '/post/' );
$leaf = $cache . '/' . substr( $key, -1 ) . '/' . substr( $key, -3, 2 );
chmod( $leaf, 0000 );
try {
    if ( ! is_executable( $leaf ) ) {
        expect( LeanStack\PageCache\evict( $cache, $host, '/post/' ), 'worker-owned key purge failed' );
        expect( 'http://127.0.0.1/leanstack-purge/post/' === $origin_calls[0][0], 'inaccessible entry treated as absent' );
        expect( array( 'Host' => $host ) === $origin_calls[0][1]['headers'], 'wrong tenant for worker purge' );
        expect( 0 === $origin_calls[0][1]['redirection'], 'loopback redirect allowed' );
    }
} finally {
    chmod( $leaf, 0700 );
}
foreach ( array( 200 => true, 412 => true, 204 => false, 403 => false, 500 => false ) as $origin_status => $expected ) {
    expect( $expected === LeanStack\PageCache\purge_origin( $host, '/some%20page/' ), 'incorrect native purge acknowledgement' );
    expect( 'http://127.0.0.1/leanstack-purge/some%2520page/' === end( $origin_calls )[0], 'encoded cache key changed' );
}
$count = count( $origin_calls );
foreach ( array( 'relative', '/%2A', '/one/%2e%2e/other', "/bad\r\nheader" ) as $unsafe ) {
    expect( ! LeanStack\PageCache\purge_origin( $host, $unsafe ), 'unsafe purge target accepted' );
}
expect( count( $origin_calls ) === $count, 'unsafe purge reached origin' );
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
