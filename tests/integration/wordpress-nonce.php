<?php
/** Verify two real WordPress actions and explicit fragments through the SSI output buffer. */

$_SERVER['REQUEST_METHOD'] = 'GET';
$_SERVER['HTTP_HOST'] = $_SERVER['SERVER_NAME'] = 'shop.test';
$_SERVER['REQUEST_URI'] = '/phase6-nonce-fixture';
define( 'WPMU_PLUGIN_DIR', $argv[2] . '/empty-mu' );
@require $argv[1] . '/wp-load.php';
require dirname( __DIR__, 2 ) . '/core/templates/leanstack-holepunch.php.tpl';

function check_fixture( bool $condition, string $label ): void {
    if ( ! $condition ) {
        throw new RuntimeException( $label );
    }
}

wp_set_current_user( 0 );
$first = wp_create_nonce( 'fixture_contact' );
$second = wp_create_nonce( 'fixture_review' );
$forms = '<form><input type="hidden" name="_wpnonce" value="' . $first . '" data-retain="yes"></form>'
    . "<form><input value='" . $second . "' class='hidden' type='hidden' name='_wpnonce'><input name='extra'></form>";
$engine = LeanStackHolePunch::get_instance();
$registered = '[leanstack_ssi id="fixture-shortcode"]fallback[/leanstack_ssi]';
check_fixture( do_shortcode( $registered ) === 'fallback', 'Unbuffered shortcode fallback changed' );
$element = '<div class="leanstack-dynamic" data-ssi-id="fixture-element">fallback</div>';
$untrusted = '<!--# include virtual="/leanstack-esi/?action=shortcode&id=untrusted" -->';

ob_start();
$engine->start_buffer();
echo $forms, do_shortcode( $registered ), $element, $untrusted;
ob_end_flush();
$html = ob_get_clean();
check_fixture( str_starts_with( $html, $forms ), 'Action-specific input markup changed' );
check_fixture( preg_match_all( '/value=[\'\"]([a-z0-9]+)[\'\"]/', $html, $found ) === 2, 'Expected exactly two nonce values' );
check_fixture( (bool) wp_verify_nonce( $found[1][0], 'fixture_contact' ) && ! wp_verify_nonce( $found[1][0], 'fixture_review' ), 'Contact nonce action mismatch' );
check_fixture( (bool) wp_verify_nonce( $found[1][1], 'fixture_review' ) && ! wp_verify_nonce( $found[1][1], 'fixture_contact' ), 'Review nonce action mismatch' );
check_fixture( strpos( $html, 'action=shortcode&id=fixture-shortcode' ) !== false, 'Shortcode did not survive filtering' );
check_fixture( strpos( $html, 'action=element&id=fixture-element' ) !== false, 'Marked element did not survive filtering' );
check_fixture( strpos( $html, '&lt;!--# include virtual="/leanstack-esi/?action=shortcode&id=untrusted' ) !== false, 'Untrusted SSI was not neutralized' );
check_fixture( strpos( $html, 'action=nonce' ) === false, 'Generic nonce was generated' );

$_GET['bricks'] = 'run';
check_fixture( $engine->filter_output_for_ssi( $forms . $element ) === $forms . $element, 'Editor markup changed' );
check_fixture( do_shortcode( '[leanstack_ssi id="fixture-shortcode"]editor body[/leanstack_ssi]' ) === 'editor body', 'Editor shortcode fallback changed' );
unset( $_GET['bricks'] );

$_GET['action'] = 'nonce';
ob_start();
leanstack_handle_esi_subrequest();
check_fixture( '' === ob_get_clean() && 410 === http_response_code(), 'Retired nonce endpoint returned a fragment' );
http_response_code( 200 );
echo "WordPress nonce and SSI checks passed\n";
