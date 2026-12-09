<?php
/** Observation plugin for the four disposable PL-02 WordPress sites. */
defined('ABSPATH') || exit;

/** Write a private receipt from the process that actually loaded this site. */
function leanstack_pl02_observe(string $path): void {
    $tmp = dirname(rtrim(ABSPATH, '/')) . '/tmp';
    $manifest = $path === 'provision' ? '/run/leanstack-pl02/peers.json' : $tmp . '/pl02-peers.json';
    $peers = json_decode(file_get_contents($manifest), true, 16, JSON_THROW_ON_ERROR);
    $checked = [];
    foreach ($peers as $domain => [$file, $socket]) {
        if (dirname($file) === $tmp) {
            continue;
        }
        $checked[$domain] = !@is_readable($file) && !@is_writable($file) && !@is_writable($socket);
    }
    $receipt = [
        'uid' => posix_geteuid(), 'gid' => posix_getegid(), 'groups' => posix_getgroups(),
        'cwd' => getcwd(), 'pid' => getmypid(), 'peers' => $checked,
        'wordpress' => get_bloginfo('version'), 'php' => PHP_VERSION,
    ];
    if ($path === 'fpm') {
        $uploads = wp_upload_dir();
        if ($uploads['error'] || ini_get('upload_tmp_dir') !== $tmp || sys_get_temp_dir() !== $tmp) {
            throw new RuntimeException('Unexpected tenant upload path');
        }
        $probe = tempnam($uploads['path'], 'pl02-');
        if ($probe === false) {
            throw new RuntimeException('Upload fixture could not start');
        }
        try {
            if (dirname($probe) !== $uploads['path'] || file_put_contents($probe, 'fixture') !== 7
                || file_get_contents($probe) !== 'fixture') {
                throw new RuntimeException('Upload fixture readback failed');
            }
        } finally {
            unlink($probe);
        }
        if (session_save_path() !== $tmp || !session_start()) {
            throw new RuntimeException('Private session could not start');
        }
        $_SESSION['pl02'] = $receipt['pid'];
        $id = session_id();
        session_write_close();
        session_id($id);
        if (!session_start() || ($_SESSION['pl02'] ?? null) !== $receipt['pid']) {
            throw new RuntimeException('Private session readback failed');
        }
        session_destroy();
    } elseif ($path === 'provision' || $path === 'replay') {
        $receipt['cgroup'] = trim(file_get_contents('/proc/self/cgroup'));
    }
    if (!file_put_contents("$tmp/pl02-$path.json", json_encode($receipt, JSON_THROW_ON_ERROR), LOCK_EX)) {
        throw new RuntimeException('Cannot write private receipt');
    }
}

add_action('wp_loaded', static function (): void {
    if (defined('WP_CLI') && WP_CLI && !is_file(dirname(rtrim(ABSPATH, '/')) . '/tmp/pl02-provision.json')
        && str_contains(file_get_contents('/proc/self/cgroup'), '/ls-wp-provision.service')) {
        leanstack_pl02_observe('provision');
    }
    if (PHP_SAPI === 'fpm-fcgi' && ($_SERVER['REMOTE_ADDR'] ?? '') === '127.0.0.1'
        && ($_SERVER['HTTP_X_LEANSTACK_PL02'] ?? '') === 'observe') {
        leanstack_pl02_observe('fpm');
    }
});
add_action('leanstack_pl02_probe', static function (string $path): void {
    if (in_array($path, ['scheduled', 'targeted'], true)) {
        leanstack_pl02_observe($path);
    }
});
