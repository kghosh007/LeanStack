<?php
/**
 * Plugin Name: LeanStack Page Cache
 * Description: Invalidate public WordPress and WooCommerce pages after a content change.
 */

declare(strict_types=1);
namespace LeanStack\PageCache;

defined( 'ABSPATH' ) || exit;

/** Register only content hooks. The old bridge can coexist during a rolling upgrade. */
function register(): void {
    if ( class_exists( 'LeanStackBridge', false ) ) {
        return;
    }
    // Capture the old public URL before unpublishing, renaming or deleting the row.
    foreach ( array( 'pre_post_update', 'before_delete_post', 'delete_attachment', 'save_post',
                     'woocommerce_update_product', 'woocommerce_update_product_variation' ) as $hook ) {
        add_action( $hook, __NAMESPACE__ . '\\queue_post', 10, 1 );
    }
    foreach ( array( 'woocommerce_product_set_stock', 'woocommerce_variation_set_stock' ) as $hook ) {
        add_action( $hook, __NAMESPACE__ . '\\queue_stock', 10, 1 );
    }
    add_action( 'shutdown', __NAMESPACE__ . '\\flush', 1 );
}
add_action( 'plugins_loaded', __NAMESPACE__ . '\\register', 11 );

/** Translate WooCommerce's stock-change callback to the affected product ID. */
function queue_stock( \WC_Product $product ): void {
    queue_post( $product->get_id() );
}

/**
 * Queue URLs served to visitors before or after a content change.
 *
 * @param int $post_id WordPress post ID supplied by the content or stock hook.
 * @return void Private writes do no cache work. Bounded batches flush during bulk edits.
 */
function queue_post( int $post_id ): void {
    $post = $post_id > 0 ? get_post( $post_id ) : null;
    if ( ! $post ) {
        return;
    }
    // WooCommerce variations can change the public parent without having a public post type.
    $variation = 'product_variation' === $post->post_type;
    $public = $variation && $post->post_parent > 0 ? get_post( $post->post_parent ) : $post;
    if ( ! $public || ! is_post_publicly_viewable( $public ) ) {
        return;
    }
    $urls = array( get_permalink( $post_id ), home_url( '/' ) );
    $posts_page = (int) get_option( 'page_for_posts' );
    if ( $posts_page ) {
        $urls[] = get_permalink( $posts_page );
    }
    if ( 'product' === $post->post_type || $variation ) {
        $urls[] = get_post_type_archive_link( 'product' );
        $parent = wp_get_post_parent_id( $post_id );
        if ( $parent ) {
            $urls[] = get_permalink( $parent );
        }
    }
    foreach ( $urls as $url ) {
        if ( is_string( $url ) && '' !== $url ) {
            Pending::$urls[ $url ] = true;
        }
    }
    // A bulk import may save thousands of posts in one process.
    if ( count( Pending::$urls ) >= 16 ) {
        flush();
    }
}

/** Request-local deduplication, released after each bounded batch. */
final class Pending {
    /** @var array<string, true> Public URLs awaiting invalidation. */
    public static array $urls = array();
}

/** Ask the configured Angie worker to purge one literal HTTPS GET key on loopback. */
function purge_origin( string $host, string $path ): bool {
    // Angie decodes the URI. Never pass a wildcard, a traversal segment or an alternate route.
    $decoded = rawurldecode( $path );
    if ( '/' !== substr( $path, 0, 1 ) || preg_match( '~[\x00-\x1f\x7f*?#\\\\]|(?:^|/)\.{1,2}(?:/|$)~', $decoded ) ) {
        return false;
    }
    // The cache key uses the original request_uri. Protect percent escapes from
    // Angie's single URI decode when it captures the path in the purge location.
    $wire_path = str_replace( '%2F', '/', rawurlencode( $path ) );
    $reply = wp_remote_get( 'http://127.0.0.1/leanstack-purge' . $wire_path, array(
        'headers' => array( 'Host' => $host ), 'timeout' => 2, 'redirection' => 0,
    ) );
    // The cache-purge module returns 412 for an absent key. The optional-module
    // vhost returns 204 without purging and cannot acknowledge this request.
    return ! is_wp_error( $reply ) && in_array( wp_remote_retrieve_response_code( $reply ), array( 200, 412 ), true );
}

/** Remove current and historical keys. A private worker directory requires a native purge. */
function evict( string $directory, string $host, string $path ): bool {
    $ok = true;
    foreach ( array_unique( array( $path, rtrim( $path, '/' ), rtrim( $path, '/' ) . '/' ) ) as $variant ) {
        if ( '' === $variant ) {
            continue;
        }
        $needs_worker = false;
        foreach ( array( 'http', 'https' ) as $scheme ) {
            foreach ( array( '', 'ls-v2:' ) as $namespace ) {
                $key = md5( $namespace . $scheme . 'GET' . $host . $variant );
                $prefix = $directory . '/' . substr( $key, -1 );
                $parent = $prefix . '/' . substr( $key, -3, 2 );
                $file = $parent . '/' . $key;
                if ( is_link( $prefix ) || is_link( $parent ) || is_link( $file ) ) {
                    $ok = false;
                    continue;
                }
                // Angie initially creates hash directories with mode 0700. A tenant's
                // file_exists() returns false for every child until it can traverse them.
                if ( ( is_dir( $prefix ) && ! is_executable( $prefix ) ) ||
                    ( is_dir( $parent ) && ! is_executable( $parent ) ) ) {
                    $needs_worker = $needs_worker || 'https' === $scheme;
                    continue;
                }
                if ( file_exists( $file ) ) {
                    if ( realpath( $parent ) !== $parent ) {
                        $ok = false;
                    } elseif ( ! is_writable( $parent ) && 'https' === $scheme ) {
                        $needs_worker = true;
                    } elseif ( ! unlink( $file ) ) {
                        $ok = false;
                    }
                }
            }
        }
        if ( $needs_worker ) {
            $ok = purge_origin( $host, $variant ) && $ok;
        }
    }
    return $ok;
}

/**
 * Purge one configured Cloudflare zone. An absent integration needs no work.
 *
 * @param list<string> $urls Validated URLs for this site.
 */
function purge_edge( array $urls ): bool {
    $zone = get_option( 'leanstack_cf_zone_id', '' );
    $token = get_option( 'leanstack_cf_api_token', '' );
    if ( '' === $zone && '' === $token ) {
        return true;
    }
    if ( ! is_string( $zone ) || ! preg_match( '/\A[0-9a-f]{32}\z/i', $zone ) ||
        ! is_string( $token ) || '' === $token ) {
        return false;
    }
    foreach ( array_chunk( $urls, 30 ) as $batch ) {
        $reply = wp_remote_post( 'https://api.cloudflare.com/client/v4/zones/' . $zone . '/purge_cache', array(
            'headers' => array( 'Authorization' => 'Bearer ' . $token, 'Content-Type' => 'application/json' ),
            'body' => wp_json_encode( array( 'files' => $batch ) ), 'timeout' => 5, 'redirection' => 0,
        ) );
        if ( is_wp_error( $reply ) || 200 !== wp_remote_retrieve_response_code( $reply ) ) {
            return false;
        }
        $body = json_decode( wp_remote_retrieve_body( $reply ), true );
        if ( ! is_array( $body ) || true !== ( $body['success'] ?? false ) ) {
            return false;
        }
    }
    return true;
}

/**
 * Bind cache invalidation to the current non-root tenant account.
 *
 * @param string $domain Primary hostname already validated by the caller.
 * @return bool Whether the process owns the cache or its registered private group proves site identity.
 */
function owns_site_cache( string $domain ): bool {
    $directory = '/var/cache/angie/sites/' . $domain;
    $receipts  = '/etc/angie/tenant-custom/' . $domain . '/.leanstack-status';
    if ( ! function_exists( 'posix_geteuid' ) || 0 === posix_geteuid() ||
        realpath( $directory ) !== $directory || ! is_dir( $directory ) || ! is_executable( $directory ) ) {
        return false;
    }
    if ( fileowner( $directory ) === posix_geteuid() ) {
        return true;
    }
    // Angie can take cache ownership on reload. The host's receipt directory retains the private group.
    if ( ! function_exists( 'posix_getegid' ) || ! function_exists( 'posix_getpwuid' ) ||
        ! function_exists( 'posix_getgrgid' ) || realpath( $receipts ) !== $receipts || ! is_dir( $receipts ) ||
        0 !== fileowner( $receipts ) || 0750 !== ( fileperms( $receipts ) & 07777 ) ) {
        return false;
    }
    $gid = posix_getegid();
    if ( 0 === $gid || filegroup( $receipts ) !== $gid ) {
        return false;
    }
    $user  = posix_getpwuid( posix_geteuid() );
    $group = posix_getgrgid( $gid );
    return is_array( $user ) && is_array( $group ) && $user['gid'] === $gid && $user['name'] === $group['name'];
}

/** Flush one batch in tenant context. Emit a diagnostic without disclosing provider credentials. */
function flush(): void {
    $urls = array_keys( Pending::$urls );
    Pending::$urls = array();
    if ( ! $urls ) {
        return;
    }
    $primary = strtolower( (string) ( getenv( 'LEANSTACK_PRIMARY_DOMAIN', true ) ?: wp_parse_url( home_url(), PHP_URL_HOST ) ) );
    if ( ! preg_match( '/\A[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\z/', $primary ) ) {
        error_log( 'LeanStack page cache: site identity unavailable' );
        return;
    }
    $directory = '/var/cache/angie/sites/' . $primary;
    $owns_cache = owns_site_cache( $primary );
    // Site creation publishes the www alias only for a two-label primary name.
    $hosts = 1 === substr_count( $primary, '.' ) ? array( $primary, 'www.' . $primary ) : array( $primary );
    $edge = array();
    $ok = $owns_cache;
    foreach ( $urls as $url ) {
        $parts = wp_parse_url( $url );
        if ( ! is_array( $parts ) || ! in_array( strtolower( $parts['host'] ?? '' ), $hosts, true ) ||
            ! in_array( $parts['scheme'] ?? '', array( 'http', 'https' ), true ) ||
            isset( $parts['user'] ) || isset( $parts['pass'] ) || isset( $parts['port'] ) ) {
            continue;
        }
        $path = $parts['path'] ?? '/';
        $edge[ $url ] = true;
        if ( $owns_cache && ! isset( $parts['query'] ) ) {
            foreach ( $hosts as $host ) {
                $ok = evict( $directory, $host, $path ) && $ok;
            }
        }
    }
    if ( $edge && ! purge_edge( array_keys( $edge ) ) ) {
        $ok = false;
    }
    if ( ! $ok ) {
        error_log( 'LeanStack page cache: purge incomplete; verify origin and CDN freshness' );
    }
}
