<?php
/** Disposable event store. Uses WordPress core's scheduling APIs unchanged. */

$home = $argv[1];
$command = $argv[2];
$option_path = $home . '/wordpress-cron';
define( 'ABSPATH', $home . '/htdocs/' );
define( 'WP_CONTENT_DIR', ABSPATH . 'wp-content' );
define( 'WPINC', 'wp-includes' );
define( 'MINUTE_IN_SECONDS', 60 );
define( 'HOUR_IN_SECONDS', 3600 );
define( 'DAY_IN_SECONDS', 86400 );
define( 'WEEK_IN_SECONDS', 604800 );

$runtime = getenv( 'LEANSTACK_WORDPRESS_CORE' );
if ( ! $runtime ) {
    throw new RuntimeException( 'Set LEANSTACK_WORDPRESS_CORE' );
}
require $runtime . '/wp-includes/plugin.php';
require $runtime . '/wp-includes/class-wp-error.php';
require $runtime . '/wp-includes/cron.php';
require dirname( __DIR__, 2 ) . '/core/templates/leanstack-cron.php.tpl';

function get_option( $name ) {
    global $option_path;
    return file_exists( $option_path ) ? unserialize( file_get_contents( $option_path ) ) : false;
}
function update_option( $name, $value ) {
    global $option_path;
    $original = get_option( $name );
    if ( $original === $value ) {
        return false;
    }
    $temporary = $option_path . '.next';
    file_put_contents( $temporary, serialize( $value ) );
    return rename( $temporary, $option_path );
}
function is_wp_error( $value ) { return $value instanceof WP_Error; }
function __( $value ) { return $value; }
function wp_get_environment_type() { return 'local'; }
function wp_installing() { return false; }
function wp_get_schedule_compat() { return false; }

add_filter( 'cron_schedules', static function ( $items ) {
    return $items + array( 'fixture_minute' => array( 'interval' => 60, 'display' => 'One minute' ) );
} );

if ( 'seed' === $command ) {
    $offset = (int) $argv[3];
    $hook = $argv[4] ?? 'store_event';
    $interval = $argv[5] ?? 'once';
    $timestamp = time() + $offset;
    $args = array( $argv[6] ?? 'fixture-private-data' );
    if ( 'object_event' === $hook ) {
        $args = array( (object) array( 'order' => 42 ) );
    }
    $value = 'once' === $interval ? wp_schedule_single_event( $timestamp, $hook, $args, true )
                                 : wp_schedule_event( $timestamp, $interval, $hook, $args, true );
    if ( true !== $value ) {
        exit( 2 );
    }
    echo $timestamp;
    exit;
}
if ( 'inventory' === $command ) {
    $rows = array();
    foreach ( _get_cron_array() as $timestamp => $hooks ) {
        foreach ( $hooks as $hook => $events ) {
            $rows[] = array( 'timestamp' => $timestamp, 'hook' => $hook, 'count' => count( $events ) );
        }
    }
    echo json_encode( $rows, JSON_THROW_ON_ERROR );
    exit;
}

$mode = $argv[3] ?? 'success';
if ( 'reschedule-fail' === $mode ) {
    add_filter( 'pre_reschedule_event', '__return_false' );
} elseif ( 'unschedule-fail' === $mode ) {
    add_filter( 'pre_unschedule_event', '__return_false' );
} elseif ( 'hold-removal' === $mode ) {
    add_filter( 'pre_unschedule_event', static function ( $unset, $timestamp, $hook, $args ) use ( $home ) {
        remove_all_filters( 'pre_unschedule_event' );
        $success = wp_unschedule_event( $timestamp, $hook, $args, true );
        file_put_contents( $home . '/mutated', 'ready' );
        sleep( 30 );
        return $success;
    }, 10, 4 );
} elseif ( 'hold-reschedule' === $mode ) {
    add_filter( 'pre_reschedule_event', static function ( $result, $event ) use ( $home ) {
        remove_all_filters( 'pre_reschedule_event' );
        $success = wp_reschedule_event( $event->timestamp, $event->schedule, $event->hook, $event->args, true );
        file_put_contents( $home . '/rescheduled', 'ready' );
        sleep( 30 );
        return $success;
    }, 10, 2 );
}
function __return_false() { return false; }

add_filter( 'leanstack_cron_idempotent_hook', static function ( $default, $hook ) {
    return 'retry_safe_event' === $hook;
}, 10, 2 );

$callback = static function ( $data ) use ( $home, $mode ) {
    if ( 'throw-before' === $mode ) {
        throw new RuntimeException( 'raw callback exception ' . $data );
    }
    file_put_contents( $home . '/callbacks', '1' . PHP_EOL, FILE_APPEND );
    if ( 'hold' === $mode ) {
        file_put_contents( $home . '/in_callback', 'ready' );
        sleep( 30 );
    } elseif ( 'throw' === $mode ) {
        echo 'raw callback output ' . $data;
        throw new RuntimeException( 'raw callback exception ' . $data );
    } elseif ( 'exit' === $mode ) {
        exit( 0 );
    } elseif ( 'journal-fail' === $mode ) {
        mkdir( $home . '/.leanstack-cron/.journal-next', 0700 );
    } elseif ( 'fatal' === $mode ) {
        trigger_error( 'raw callback fatal ' . $data, E_USER_ERROR );
    }
};
foreach ( array( 'store_event', 'retry_safe_event', 'object_event', 'action_scheduler_run_queue' ) as $hook ) {
    add_action( $hook, $callback );
}

if ( 'load' === $command ) {
    return;
}
$result = match ( $command ) {
    'status' => leanstack_cron_status(),
    'retry' => leanstack_cron_retry( $argv[4] ),
    'ack' => leanstack_cron_acknowledge( $argv[4] ),
    default => leanstack_run_due_cron( $argv[4] ?? 'ls-cron-queue' ),
};
echo json_encode( $result, JSON_THROW_ON_ERROR );
