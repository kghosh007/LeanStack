<?php
/**
 * Plugin Name: LeanStack Site Settings
 * Description: Request and verify page cache and PHP protection changes for this site.
 */

declare(strict_types=1);

namespace LeanStack\Settings;

if ( ! defined( 'ABSPATH' ) || ! is_admin() || is_multisite() ) {
	return;
}

const POLICIES = array(
	'cache' => 'cache-config.conf',
	'php'   => 'php-hardening.json',
);

add_action( 'admin_menu', __NAMESPACE__ . '\\register_page' );
add_action( 'admin_post_leanstack_settings', __NAMESPACE__ . '\\save' );

/** Register one site settings screen without loading assets on other pages. */
function register_page(): void {
	add_options_page( 'LeanStack', 'LeanStack', 'manage_options', 'leanstack', __NAMESPACE__ . '\\render' );
}

/** Require a local administrator and the primary domain supplied by the site's FPM pool. */
function domain(): string {
	$host = getenv( 'LEANSTACK_PRIMARY_DOMAIN', true );
	if ( ! current_user_can( 'manage_options' ) || ! $host || $host !== wp_parse_url( home_url(), PHP_URL_HOST ) ) {
		wp_die( 'LeanStack settings require an administrator on the registered site.', '', array( 'response' => 403 ) );
	}
	return $host;
}

/**
 * Exchange a bounded line with the local Gatekeeper. A lost response never implies success.
 *
 * @param array<string,mixed> $request Site policy view or typed edit without a tenant selector.
 * @return array<string,mixed> Host response or an unconfirmed status.
 */
function exchange( array $request ): array {
	$unknown = array( 'status' => 'unconfirmed' );
	$line = wp_json_encode( array( 'version' => 1 ) + $request ) . "\n";
	// @kg-allow KG-WARN-AT-OP: A missing host socket must not disclose paths in wp-admin.
	$peer = @stream_socket_client( 'unix:///run/leanstack-settings.sock', $errno, $error, 1.0 );
	if ( ! $peer ) {
		return $unknown;
	}
	try {
		stream_set_timeout( $peer, 2 );
		if ( fwrite( $peer, $line ) !== strlen( $line ) ) {
			return $unknown;
		}
		$reply = fgets( $peer, 2049 );
		$data = $reply && str_ends_with( $reply, "\n" ) ? json_decode( $reply, true, 8 ) : null;
		return is_array( $data ) && is_string( $data['status'] ?? null ) ? $data : $unknown;
	} finally {
		fclose( $peer );
	}
}

/**
 * Build a typed policy from exact form fields. Reject arrays, extra directives and coercions.
 *
 * @param string $tab Registered settings section.
 * @param array<string,mixed> $fields Unslashed policy fields only.
 * @return array<string,bool|int|string> Empty on invalid input.
 */
function policy( string $tab, array $fields ): array {
	if ( 'cache' === $tab && count( $fields ) === 2 && in_array( $fields['enabled'] ?? null, array( '0', '1' ), true ) ) {
		$seconds = $fields['seconds'] ?? null;
		if ( is_string( $seconds ) && preg_match( '/^[1-9][0-9]{0,5}$/D', $seconds ) && (int) $seconds <= 604800 ) {
			return array( 'enabled' => '1' === $fields['enabled'], 'seconds' => (int) $seconds );
		}
	}
	if ( 'php' === $tab && array( 'mode' => 'strict' ) === $fields ) {
		return $fields;
	}
	if ( 'php' === $tab && array( 'mode' => 'benchmark' ) === $fields ) {
		return $fields + array( 'revert_at' => time() + 900 );
	}
	return array();
}

/** Authorize one POST for this site, action, request and form revision. Only the host applies it. */
function save(): void {
	$host = domain();
	$post = wp_unslash( $_POST );
	$tab = $post['tab'] ?? null;
	$id = $post['id'] ?? null;
	$expected = $post['expected'] ?? null;
	$nonce = $post['_wpnonce'] ?? null;
	if ( 'POST' !== ( $_SERVER['REQUEST_METHOD'] ?? '' ) || 'leanstack_settings' !== ( $post['action'] ?? null )
		|| ! is_string( $tab ) || ! isset( POLICIES[ $tab ] )
		|| ! is_string( $id ) || ! preg_match( '/^[a-f0-9]{32}$/D', $id )
		|| ! is_string( $expected ) || ! preg_match( '/^[a-f0-9]{64}$/D', $expected )
		|| ! is_string( $nonce ) || ! wp_verify_nonce( $nonce, "leanstack:$host:$tab:$id:$expected" ) ) {
		wp_die( 'This form is invalid or has expired. Reload LeanStack settings.', '', array( 'response' => 403 ) );
	}
	unset( $post['action'], $post['tab'], $post['id'], $post['expected'], $post['_wpnonce'] );
	$value = policy( $tab, $post );
	if ( ! $value ) {
		wp_die( 'Settings rejected. Check the fields and allowed values.', '', array( 'response' => 400, 'back_link' => true ) );
	}
	$reply = exchange( array( 'id' => $id, 'artifact' => POLICIES[ $tab ], 'expected' => $expected, 'actor' => get_current_user_id(), 'value' => $value ) );
	$status = $reply['status'];
	if ( in_array( $status, array( 'busy', 'rejected', 'conflict' ), true ) ) {
		$codes = array( 'busy' => 503, 'rejected' => 400, 'conflict' => 409 );
		wp_die( esc_html( outcome( $status ) ), '', array( 'response' => $codes[ $status ], 'back_link' => true ) );
	}
	// A timeout can follow admission. Look up this ID instead of submitting another change.
	wp_safe_redirect( admin_url( "options-general.php?page=leanstack&tab=$tab&ls_id=$id" ), 303 );
	exit;
}

/**
 * Keep private diagnostics out of the dashboard.
 *
 * @param string $status Gatekeeper result code.
 * @return string Plain language outcome for this request.
 */
function outcome( string $status ): string {
	return match ( $status ) {
		'pending' => 'Accepted. Waiting for the host to apply your changes.',
		'applied' => 'Applied and verified.',
		'expired' => 'The test ended. Strict protection is back on.',
		'busy' => 'The host is busy. Try again shortly.',
		'superseded' => 'A newer request replaced this change.',
		'conflict' => 'Settings changed since you opened the form. Reload and review them.',
		'rejected' => 'The host rejected these values. Check your settings.',
		'failed' => 'The host could not apply this change. Contact your host administrator.',
		'recovery_required' => 'Recovery required. Contact your host administrator.',
		'unknown' => 'No result is available for this request. Check the current settings before retrying.',
		default => 'The host could not confirm this change. Check again before retrying.',
	};
}

/** Show the host's current settings and the requested outcome independently of form input. */
function render(): void {
	$host = domain();
	$tab = 'php' === ( $_GET['tab'] ?? '' ) ? 'php' : 'cache';
	$request = array( 'view' => POLICIES[ $tab ] );
	if ( isset( $_GET['ls_id'] ) ) {
		$id = $_GET['ls_id'];
		if ( ! is_string( $id ) || ! preg_match( '/^[a-f0-9]{32}$/D', $id ) ) {
			wp_die( 'Invalid request identifier.', '', array( 'response' => 400 ) );
		}
		$request['id'] = $id;
	}
	$data = exchange( $request );
	$url = admin_url( 'options-general.php?page=leanstack&tab=' );
	?>
	<div class="wrap kg-ui" id="ls-settings">
		<h1>LeanStack</h1>
		<p><?php echo esc_html( $host ); ?></p>
		<nav class="nav-tab-wrapper" aria-label="Site settings">
			<?php foreach ( array( 'cache' => 'Page cache', 'php' => 'PHP protection' ) as $key => $label ) : ?>
				<a class="nav-tab<?php echo $key === $tab ? ' nav-tab-active' : ''; ?>" href="<?php echo esc_url( $url . $key ); ?>"
					<?php if ( $key === $tab ) : ?>aria-current="page"<?php endif; ?>><?php echo esc_html( $label ); ?></a>
			<?php endforeach; ?>
		</nav>
		<?php
		if ( 'ready' !== $data['status'] || $host !== ( $data['domain'] ?? null ) ) {
			$message = 'busy' === $data['status'] ? outcome( 'busy' ) : 'Settings unavailable. Contact your host administrator if this continues.';
			echo '<p role="alert">' . esc_html( $message ) . '</p><a href="">Check again</a></div>';
			return;
		}
		$current = $data['current'];
		$status = $data['result']['status'];
		$expected = $data['expected'];
		$id = bin2hex( random_bytes( 16 ) );
		?>
		<style>
			#ls-settings {max-width:680px}
			#ls-settings form {margin-top:20px;background:#fff;border:1px solid #dcdcde;border-radius:10px;padding:clamp(16px,4vw,28px)}
			#ls-settings h2 {margin:0 0 10px}
			#ls-settings label {display:block;font-weight:600;margin:20px 0 6px}
			#ls-settings :is(input[type=number],select) {width:100%;max-width:320px;min-height:38px;border-radius:6px}
			#ls-settings button {margin-top:24px;padding:4px 16px;border-radius:6px}
			#ls-settings [role=status] {padding:12px 16px;background:white;border-inline-start:4px solid #646970}
			#ls-settings [data-state=applied] {border-color:#008a20}
			#ls-settings [role=status] a {white-space:nowrap;margin-inline-start:8px}
		</style>
		<?php if ( 'none' !== $status ) : ?>
			<p role="status" data-state="<?php echo esc_attr( $status ); ?>">
				<?php echo esc_html( outcome( $status ) ); ?>
				<a href="">Check status</a>
			</p>
		<?php endif; ?>
		<form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>">
			<input type="hidden" name="action" value="leanstack_settings">
			<input type="hidden" name="tab" value="<?php echo esc_attr( $tab ); ?>">
			<input type="hidden" name="id" value="<?php echo esc_attr( $id ); ?>">
			<input type="hidden" name="expected" value="<?php echo esc_attr( $expected ); ?>">
			<?php wp_nonce_field( "leanstack:$host:$tab:$id:$expected", '_wpnonce', false ); ?>
			<?php if ( 'cache' === $tab ) : ?>
				<h2>Page cache</h2>
				<p class="description">Store public pages so visitors can load them faster.</p>
				<label for="ls-enabled">Cache public pages</label>
				<select id="ls-enabled" name="enabled">
					<option value="1" <?php selected( $current['enabled'], true ); ?>>On</option>
					<option value="0" <?php selected( $current['enabled'], false ); ?>>Off</option>
				</select>
				<label for="ls-seconds">Lifetime in seconds</label>
				<input type="number" required min="1" max="604800" step="1" id="ls-seconds" name="seconds"
					aria-describedby="ls-range" value="<?php echo esc_attr( (string) $current['seconds'] ); ?>">
				<p id="ls-range" class="description">Choose 1 to 604,800 seconds (7 days) for new copies.</p>
			<?php else : ?>
				<h2>PHP protection</h2>
				<p><?php echo 'strict' === $current['mode'] ? 'Strict protection is on.' : 'Strict protection is off.'; ?></p>
				<label for="ls-mode">Protection mode</label>
				<select name="mode" id="ls-mode" aria-describedby="ls-risk">
					<option value="strict">Strict (recommended)</option>
					<option value="benchmark">Performance test for 15 minutes</option>
				</select>
				<p id="ls-risk" class="description">Tests temporarily allow curl_multi_exec and parse_ini_file. Strict protection resumes automatically.</p>
			<?php endif; ?>
			<div><button class="button button-primary" type="submit">Save changes</button></div>
		</form>
	</div>
	<?php
}
