<?php
/**
 * Plugin Name: LeanStack Transactional Email & SMTP
 * Description: Zero-daemon authenticated transactional email delivery via PHPMailer integration and OS msmtp relay sync.
 * Version: 1.0.0
 * Author: LeanStack
 */

declare(strict_types=1);

if ( ! defined( 'ABSPATH' ) ) {
    exit;
}

class LeanStackSMTP {

    private static $instance = null;
    private $config = null;

    /** Register one mail handler per request. */
    public static function get_instance(): self {
        if ( null === self::$instance ) {
            self::$instance = new self();
        }
        return self::$instance;
    }

    /** Stop invalid SMTP submissions before WordPress initializes a transport. */
    private function __construct() {
        add_filter( 'pre_wp_mail', function ( $result ) {
            return null === $result && ! empty( $this->get_config()['invalid'] ) ? false : $result;
        } );
        add_action( 'phpmailer_init', array( $this, 'configure_phpmailer' ), 999 );
        add_action( 'wp_mail_failed', array( $this, 'log_mail_failure' ) );
        add_action( 'wp_mail_succeeded', array( $this, 'log_mail_success' ) );
    }

    /**
     * Select the first configured source without combining credentials across sources.
     *
     * @return array<string,mixed> Raw settings with their source and enablement.
     */
    private function settings(): array {
        $host = getenv( 'SMTP_HOST' );
        if ( false !== $host && '' !== $host ) {
            $port = (string) getenv( 'SMTP_PORT' );
            $secure = (string) getenv( 'SMTP_SECURE' );
            return array(
                'source' => 'environment', 'enabled' => true, 'host' => $host,
                'port' => '' === $port ? 587 : $port,
                'encryption' => '' === $secure ? 'tls' : $secure,
                'user' => (string) getenv( 'SMTP_USER' ), 'pass' => (string) getenv( 'SMTP_PASS' ),
                'from_email' => (string) getenv( 'SMTP_FROM' ), 'from_name' => (string) getenv( 'SMTP_NAME' ),
            );
        }
        if ( defined( 'LEANSTACK_SMTP_HOST' ) && '' !== LEANSTACK_SMTP_HOST ) {
            return array(
                'source' => 'constant', 'host' => LEANSTACK_SMTP_HOST,
                'enabled' => ! defined( 'LEANSTACK_SMTP_ENABLED' ) || LEANSTACK_SMTP_ENABLED,
                'port' => defined( 'LEANSTACK_SMTP_PORT' ) ? LEANSTACK_SMTP_PORT : 587,
                'encryption' => defined( 'LEANSTACK_SMTP_SECURE' ) ? LEANSTACK_SMTP_SECURE : 'tls',
                'auth' => defined( 'LEANSTACK_SMTP_AUTH' ) ? LEANSTACK_SMTP_AUTH : null,
                'user' => defined( 'LEANSTACK_SMTP_USER' ) ? LEANSTACK_SMTP_USER : '',
                'pass' => defined( 'LEANSTACK_SMTP_PASS' ) ? LEANSTACK_SMTP_PASS : '',
                'from_email' => defined( 'LEANSTACK_SMTP_FROM' ) ? LEANSTACK_SMTP_FROM : '',
                'from_name' => defined( 'LEANSTACK_SMTP_NAME' ) ? LEANSTACK_SMTP_NAME : '',
            );
        }

        $home = dirname( ABSPATH );
        foreach ( array( $home . '/.leanstack-smtp.json', $home . '/config/smtp.json', WP_CONTENT_DIR . '/smtp.json' ) as $file ) {
            if ( ! @is_file( $file ) ) {
                continue;
            }
            $raw = @file_get_contents( $file, false, null, 0, 65537 );
            $data = is_string( $raw ) && strlen( $raw ) <= 65536 ? json_decode( $raw, true ) : null;
            if ( ! is_array( $data ) ) {
                return array( 'source' => 'json', 'enabled' => true, 'host' => '' );
            }
            return array( 'source' => 'json', 'enabled' => $data['enabled'] ?? true ) + $data;
        }
        $option = get_option( 'leanstack_smtp_settings' );
        if ( is_array( $option ) && ( ! empty( $option['host'] ) || ! empty( $option['enabled'] ) ) ) {
            return array( 'source' => 'option', 'enabled' => $option['enabled'] ?? false ) + $option;
        }
        return array( 'source' => 'none', 'enabled' => false );
    }

    /** Reject invalid destinations, ambiguous transport settings and multiline relay directives before use. */
    private static function valid( #[\SensitiveParameter] array $cfg ): bool {
        foreach ( array( 'enabled', 'auth' ) as $flag ) {
            if ( ! in_array( $cfg[ $flag ] ?? false, array( false, true, 0, 1, '0', '1', '' ), true ) ) {
                return false;
            }
        }
        foreach ( array( 'host', 'encryption', 'user', 'pass', 'from_email', 'from_name' ) as $field ) {
            if ( array_key_exists( $field, $cfg ) && ( ! is_string( $cfg[ $field ] ) || preg_match( '/[\r\n\x00]/', $cfg[ $field ] ) ) ) {
                return false;
            }
        }
        if ( ! empty( $cfg['from_email'] ) && ! is_email( $cfg['from_email'] ) ) {
            return false;
        }
        if ( empty( $cfg['enabled'] ) ) {
            return true;
        }
        $port = $cfg['port'] ?? null;
        return ! empty( $cfg['host'] )
            && ( filter_var( $cfg['host'], FILTER_VALIDATE_DOMAIN, FILTER_FLAG_HOSTNAME ) || filter_var( $cfg['host'], FILTER_VALIDATE_IP ) )
            && ( is_int( $port ) || ( is_string( $port ) && preg_match( '/^[0-9]{1,5}$/D', $port ) ) )
            && (int) $port >= 1 && (int) $port <= 65535
            && in_array( $cfg['encryption'] ?? null, array( 'ssl', 'tls', 'none', '' ), true )
            && ( empty( $cfg['auth'] ) || ( '' !== ( $cfg['user'] ?? '' ) && '' !== ( $cfg['pass'] ?? '' ) ) );
    }

    /**
     * Cache the selected transport for this request. Invalid settings block mail instead of changing transports.
     *
     * @return array<string,mixed> Source, transport, credentials and sender. Never log this result.
     */
    public function get_config(): array {
        if ( null !== $this->config ) {
            return $this->config;
        }
        $settings = $this->settings();
        $defaults = array(
            'enabled' => false, 'source' => $settings['source'], 'host' => '', 'port' => 587,
            'encryption' => 'tls', 'auth' => true, 'user' => '', 'pass' => '', 'from_email' => '', 'from_name' => '',
        );
        $cfg = array_intersect_key( $settings, $defaults ) + $defaults;
        $cfg['auth'] = $settings['auth'] ?? ( '' !== $cfg['user'] );
        if ( is_string( $cfg['encryption'] ) ) {
            $cfg['encryption'] = strtolower( $cfg['encryption'] );
        }
        if ( ! self::valid( $cfg ) ) {
            return $this->config = $defaults + array( 'invalid' => true );
        }
        $cfg['enabled'] = (bool) $cfg['enabled'];
        $cfg['auth'] = (bool) $cfg['auth'];
        $cfg['port'] = (int) $cfg['port'];
        $cfg['user'] = sanitize_text_field( $cfg['user'] );
        $cfg['from_name'] = sanitize_text_field( $cfg['from_name'] );
        return $this->config = $cfg;
    }

    /**
     * Configure the current WordPress mailer without sending or opening a socket.
     *
     * @param \PHPMailer\PHPMailer\PHPMailer $phpmailer WordPress mailer, updated in place.
     */
    public function configure_phpmailer( object $phpmailer ): void {
        $cfg = $this->get_config();
        if ( ! empty( $cfg['invalid'] ) ) {
            return;
        }
        if ( empty( $cfg['enabled'] ) || empty( $cfg['host'] ) ) {
            // Native PHP mail fallback (zero external SMTP dependency)
            $phpmailer->isMail();
            $from_email = ! empty( $cfg['from_email'] ) ? $cfg['from_email'] : get_option( 'admin_email' );
            if ( ! empty( $from_email ) && is_email( $from_email ) ) {
                $from_name = ! empty( $cfg['from_name'] ) ? $cfg['from_name'] : get_bloginfo( 'name' );
                $phpmailer->setFrom( $from_email, $from_name );
            }
            return;
        }

        $phpmailer->isSMTP();
        $phpmailer->Host       = $cfg['host'];
        $phpmailer->Port       = (int) $cfg['port'];
        $phpmailer->SMTPAuth   = ! empty( $cfg['auth'] );

        if ( $phpmailer->SMTPAuth ) {
            $phpmailer->Username = $cfg['user'];
            $phpmailer->Password = $cfg['pass'];
        }

        if ( 'ssl' === $cfg['encryption'] ) {
            $phpmailer->SMTPSecure = 'ssl';
        } elseif ( 'tls' === $cfg['encryption'] ) {
            $phpmailer->SMTPSecure = 'tls';
        } else {
            $phpmailer->SMTPSecure = '';
            $phpmailer->SMTPAutoTLS = false;
        }

        $from_email = ! empty( $cfg['from_email'] ) ? $cfg['from_email'] : get_option( 'admin_email' );
        if ( ! empty( $from_email ) && is_email( $from_email ) ) {
            $from_name = ! empty( $cfg['from_name'] ) ? $cfg['from_name'] : get_bloginfo( 'name' );
            $phpmailer->setFrom( $from_email, $from_name );
        }
    }

    /**
     * Retain delivery failures for an hour and append to the tenant log if available.
     *
     * @param mixed $wp_error Ignore hook values other than WP_Error.
     */
    public function log_mail_failure( mixed $wp_error ): void {
        if ( is_wp_error( $wp_error ) ) {
            $msg = $wp_error->get_error_message();
            if ( false !== strpos( $msg, 'Connection refused' ) || false !== strpos( $msg, 'connect() failed' ) ) {
                $msg .= ' ' . __( '(Outbound mail port blocked or external SMTP not configured. Configure authenticated SMTP in Tools > LeanStack Cache > SMTP.)', 'leanstack' );
            }
            set_transient( 'leanstack_last_mail_error', $msg, 3600 );

            $home_dir = dirname( ABSPATH );
            $mail_log = $home_dir . '/logs/mail.log';
            if ( is_dir( $home_dir . '/logs' ) ) {
                $entry = sprintf( "[%s] FAILED: %s\n", current_time( 'mysql' ), $msg );
                @file_put_contents( $mail_log, $entry, FILE_APPEND );
            }
        }
    }

    /**
     * Logs successful email dispatches to logs/mail.log.
     *
     * @param array{to?:string|string[],subject?:string} $mail_data WordPress delivery details.
     */
    public function log_mail_success( mixed $mail_data ): void {
        $home_dir = dirname( ABSPATH );
        $mail_log = $home_dir . '/logs/mail.log';
        if ( is_dir( $home_dir . '/logs' ) ) {
            $to = isset( $mail_data['to'] ) ? ( is_array( $mail_data['to'] ) ? implode( ', ', $mail_data['to'] ) : $mail_data['to'] ) : 'unknown';
            $subj = isset( $mail_data['subject'] ) ? $mail_data['subject'] : '';
            $cfg = $this->get_config();
            $mode = ( ! empty( $cfg['enabled'] ) && ! empty( $cfg['host'] ) ) ? 'SMTP' : 'PHP-MAIL';
            $entry = sprintf( "[%s] SENT [%s]: To: %s | Subject: %s\n", current_time( 'mysql' ), $mode, $to, $subj );
            @file_put_contents( $mail_log, $entry, FILE_APPEND );
        }
    }

    /**
     * Publish a complete private relay file, keeping the existing file on failure.
     *
     * @param array<string,mixed>|null $cfg Explicit relay settings or null for the current source.
     */
    public function sync_msmtprc( #[\SensitiveParameter] ?array $cfg = null ): bool {
        if ( null === $cfg ) {
            $cfg = $this->get_config();
        }
        if ( ! empty( $cfg['invalid'] ) || ! self::valid( $cfg ) ) {
            return false;
        }

        $home_dir = dirname( ABSPATH );
        $msmtprc = $home_dir . '/.msmtprc';
        $log_dir = $home_dir . '/logs';

        if ( ! is_writable( $home_dir ) || is_link( $msmtprc ) || ( file_exists( $msmtprc ) && ! is_file( $msmtprc ) ) ) {
            return false;
        }

        $is_custom_smtp = ( ! empty( $cfg['enabled'] ) && ! empty( $cfg['host'] ) );
        $host     = $is_custom_smtp ? $cfg['host'] : '127.0.0.1';
        $port     = $is_custom_smtp ? (int) $cfg['port'] : 25;
        $from     = ! empty( $cfg['from_email'] ) ? $cfg['from_email'] : get_option( 'admin_email' );
        if ( ! is_string( $from ) || ! is_email( $from ) || preg_match( '/[\r\n\x00]/', $from ) ) {
            return false;
        }
        $auth     = $is_custom_smtp ? ( ! empty( $cfg['auth'] ) ? 'on' : 'off' ) : 'off';
        $tls_mode = $is_custom_smtp ? ( ( 'ssl' === $cfg['encryption'] || 'tls' === $cfg['encryption'] ) ? 'on' : 'off' ) : 'off';
        $tls_starttls = $is_custom_smtp ? ( ( 'tls' === $cfg['encryption'] ) ? 'on' : 'off' ) : 'off';

        $msmtp_content  = "# LeanStack Lightweight OS Mail Relay Configuration (msmtp)\n";
        $msmtp_content .= "# Strict permissions enforced: chmod 600\n";
        $msmtp_content .= "defaults\n";
        $msmtp_content .= "auth           " . $auth . "\n";
        $msmtp_content .= "tls            " . $tls_mode . "\n";
        if ( 'on' === $tls_mode ) {
            $msmtp_content .= "tls_starttls   " . $tls_starttls . "\n";
            $msmtp_content .= "tls_trust_file /etc/ssl/certs/ca-certificates.crt\n";
        }
        if ( is_dir( $log_dir ) ) {
            $msmtp_content .= "logfile        " . $log_dir . "/msmtp.log\n";
        }
        $msmtp_content .= "\n";
        $msmtp_content .= "account        default\n";
        $msmtp_content .= "host           " . $host . "\n";
        $msmtp_content .= "port           " . $port . "\n";
        $msmtp_content .= "from           " . $from . "\n";
        if ( 'on' === $auth ) {
            $msmtp_content .= "user           " . $cfg['user'] . "\n";
            $msmtp_content .= "password       " . $cfg['pass'] . "\n";
        }

        $stage = @tempnam( $home_dir, '.msmtprc-' );
        if ( false === $stage ) {
            return false;
        }
        if ( dirname( $stage ) === $home_dir && @chmod( $stage, 0600 )
            && strlen( $msmtp_content ) === @file_put_contents( $stage, $msmtp_content )
            && @rename( $stage, $msmtprc ) ) {
            return true;
        }
        @unlink( $stage );
        return false;
    }
}

add_action( 'plugins_loaded', array( 'LeanStackSMTP', 'get_instance' ), 1 );

if ( ! function_exists( 'leanstack_get_smtp_config' ) ) {
    /**
     * Read the selected mail settings for this request.
     *
     * @return array<string,mixed> Private configuration, including credentials.
     */
    function leanstack_get_smtp_config(): array {
        return LeanStackSMTP::get_instance()->get_config();
    }
}

if ( ! function_exists( 'leanstack_sync_msmtprc' ) ) {
    /**
     * Return whether the tenant relay was safely published.
     *
     * @param array<string,mixed>|null $cfg Explicit settings or null for the selected configuration.
     */
    function leanstack_sync_msmtprc( #[\SensitiveParameter] ?array $cfg = null ): bool {
        return LeanStackSMTP::get_instance()->sync_msmtprc( $cfg );
    }
}
