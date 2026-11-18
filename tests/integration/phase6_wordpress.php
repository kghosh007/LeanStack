<?php
/** Invoke a real authenticated WordPress settings action or render its bounded receipt. */

$_SERVER['REQUEST_METHOD'] = 'POST';
$_SERVER['HTTP_HOST'] = $_SERVER['SERVER_NAME'] = 'alias-not-primary.test';
$_SERVER['REQUEST_URI'] = '/wp-admin/admin-post.php';
define( 'WP_ADMIN', true );
define( 'WPMU_PLUGIN_DIR', $argv[2] . '/empty-mu' );
@require $argv[1] . '/wp-load.php';
require dirname( __DIR__, 2 ) . '/core/templates/leanstack-bridge.php.tpl';

$bridge = LeanStackBridge::get_instance();
$reflection = new ReflectionClass( $bridge );
$directory = $argv[2];
foreach ( array( 'settings_dir', 'nginx_dir' ) as $property ) {
    $reflection->getProperty( $property )->setValue( $bridge, $directory );
}

$operation = $argv[3];
$input = json_decode( $argv[4] ?? '{}', true, 8, JSON_THROW_ON_ERROR );
putenv( 'LEANSTACK_PRIMARY_DOMAIN=shop.test' );
if ( 'receipt' === $operation ) {
    $result = $reflection->getMethod( 'receipt_status' )->invoke( $bridge, json_encode( $input ), 'shop.test', $argv[5], $argv[6] );
    echo json_encode( $result, JSON_THROW_ON_ERROR );
    exit;
}
if ( 'status' === $operation ) {
    echo json_encode( $reflection->getMethod( 'get_status' )->invoke( $bridge, $argv[5] ), JSON_THROW_ON_ERROR );
    exit;
}
if ( 'cache-config' === $operation ) {
    echo json_encode( $bridge->get_cache_config(), JSON_THROW_ON_ERROR );
    exit;
}
if ( 'purge-keys' === $operation ) {
    $keys = $reflection->getMethod( 'purge_cache_hashes' )->invoke( $bridge, 'shop.test', '/catalog' );
    echo json_encode( iterator_to_array( $keys ), JSON_THROW_ON_ERROR );
    exit;
}

wp_set_current_user( (int) ( $input['user'] ?? 1 ) );
$_SERVER['REQUEST_METHOD'] = $input['method'] ?? 'POST';
$_POST = wp_slash( $input['form'] ?? array() );
$actions = array( 'cache' => 'cache_config', 'rules' => 'nginx_rules', 'headers' => 'security_headers' );
$action = $actions[ $operation ];
$_REQUEST = $_POST;
$_REQUEST['leanstack_nonce'] = wp_create_nonce( 'leanstack_save_' . ( $input['nonce_scope'] ?? $action ) . '_action' );
add_filter( 'wp_redirect', static function ( $location, $status ) {
    echo json_encode( array( 'http' => $status, 'redirect' => $location ), JSON_THROW_ON_ERROR );
    return $location;
}, 10, 2 );
add_filter( 'wp_die_handler', static function () {
    return static function ( $message, $title, $args ) {
        echo json_encode( array( 'http' => $args['response'] ?? 500, 'message' => strip_tags( (string) $message ) ), JSON_THROW_ON_ERROR );
        exit;
    };
} );
do_action( 'admin_post_leanstack_save_' . $action );
throw new RuntimeException( 'WordPress settings action did not complete' );
