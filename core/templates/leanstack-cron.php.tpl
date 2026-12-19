<?php
/**
 * Plugin Name: LeanStack Cron Runner
 * Description: Coordinates managed WordPress cron execution and review.
 */

declare(strict_types=1);

if ( ! defined( 'ABSPATH' ) ) {
    return;
}

/** Holds the site lease, private event journal and bounded execution summaries. */
final class LeanStack_Cron_State {
    private const MAX_STATE = 1048576;
    private const MAX_PAYLOAD_BYTES = 524288;
    private const MAX_PENDING = 64;
    private const MAX_BLOCKED_LABELS = 10;
    private const GROWTH_RESERVE = 131072;
    private string $directory;
    private int $owner;
    private $lock = null;
    public array $data;

    /** Locate private state from the same real WordPress root in CLI and FPM. */
    public function __construct() {
        $root = realpath( ABSPATH );
        if ( ! $root || dirname( $root ) === DIRECTORY_SEPARATOR || preg_match( '~^/home/[^/]+$~', $root ) ) {
            throw new RuntimeException( 'state_path' );
        }
        $parent = dirname( $root );
        if ( preg_match( '~^(.*/home/[^/]+)/(?:htdocs|public_html|www)(?:/|$)~', $root, $tenant ) ) {
            $parent = $tenant[1];
        }
        $this->directory = $parent . '/.leanstack-cron';
        $owner = function_exists( 'posix_geteuid' ) ? posix_geteuid() : @fileowner( $parent );
        if ( false === $owner ) {
            throw new RuntimeException( 'state_owner' );
        }
        $this->owner = $owner;
    }

    /** Acquire the nonblocking site lock. Return false only for contention. */
    public function acquire(): bool {
        $old = umask( 0077 );
        try {
            $path = $this->open_lock();
        } finally {
            umask( $old );
        }
        $this->check_file( $path, $this->lock );
        if ( ! @flock( $this->lock, LOCK_EX | LOCK_NB, $busy ) ) {
            if ( $busy ) {
                return false;
            }
            throw new RuntimeException( 'lock_acquire' );
        }
        $this->check_file( $path, $this->lock );
        // A new owner may see a journal or directory published just before its writer was killed.
        self::sync_directory( dirname( $this->directory ) );
        self::sync_directory( $this->directory );
        return true;
    }

    /** Open the persistent lease under the private umask. Return its path for inode checks or throw on failure. */
    private function open_lock(): string {
        if ( ! is_dir( $this->directory ) ) {
            @mkdir( $this->directory, 0700 );
        }
        $this->check_directory();
        $path = $this->directory . '/lock';
        if ( ! file_exists( $path ) && ! is_link( $path ) ) {
            $this->lock = @fopen( $path, 'x+' );
        }
        if ( ! is_resource( $this->lock ) ) {
            $this->check_file( $path );
            $this->lock = @fopen( $path, 'r+' );
        }
        if ( ! is_resource( $this->lock ) ) {
            throw new RuntimeException( 'lock_open' );
        }
        return $path;
    }

    /** Close our lease and keep its inode for subsequent owners. */
    public function close(): void {
        if ( is_resource( $this->lock ) ) {
            fclose( $this->lock );
            $this->lock = null;
        }
    }

    /** Reject a missing, linked or non-private state directory with a RuntimeException. */
    private function check_directory(): void {
        clearstatcache( true, $this->directory );
        $stat = @lstat( $this->directory );
        if ( ! $stat || 0040700 !== ( $stat['mode'] & 0170777 ) || $stat['uid'] !== $this->owner ) {
            throw new RuntimeException( 'state_directory' );
        }
    }

    /**
     * Reject unsafe ownership, mode, link count or a replaced inode before using a journal or lease.
     *
     * @param resource|null $stream Open handle to compare with the path, if already acquired.
     */
    private function check_file( string $path, $stream = null ): void {
        clearstatcache( true, $path );
        $stat = @lstat( $path );
        $open = $stream ? fstat( $stream ) : $stat;
        if ( ! $stat || ! $open || 0100600 !== ( $stat['mode'] & 0170777 ) || 1 !== $stat['nlink']
            || $stat['uid'] !== $this->owner || $open['dev'] !== $stat['dev'] || $open['ino'] !== $stat['ino'] ) {
            throw new RuntimeException( 'state_file' );
        }
    }

    /** Read current state or bounded, sanitized legacy telemetry. No locks or writes. */
    public function load(): void {
        $path = $this->directory . '/journal.json';
        if ( file_exists( $this->directory ) || is_link( $this->directory ) ) {
            $this->check_directory();
        }
        if ( ! file_exists( $path ) && ! is_link( $path ) ) {
            $legacy = $this->legacy();
            $this->data = array( 'version' => 1, 'pending' => array(), 'run' => null, 'summary' => $legacy );
            return;
        }
        $this->check_file( $path );
        $raw = @file_get_contents( $path, false, null, 0, self::MAX_STATE + 1 );
        if ( false === $raw || strlen( $raw ) > self::MAX_STATE ) {
            throw new RuntimeException( 'state_size' );
        }
        $state = json_decode( $raw, true, 16, JSON_THROW_ON_ERROR );
        if ( ! is_array( $state ) || 1 !== ( $state['version'] ?? null ) || ! is_array( $state['pending'] ?? null )
            || count( $state['pending'] ) > self::MAX_PENDING || ! is_array( $state['summary'] ?? null )
            || ! array_key_exists( 'run', $state ) || ( null !== $state['run'] && ! self::valid_run( $state['run'] ) ) ) {
            throw new RuntimeException( 'state_schema' );
        }
        foreach ( $state['pending'] as $id => $event ) {
            if ( ! self::valid_event( $id, $event ) ) {
                throw new RuntimeException( 'event_schema' );
            }
        }
        $this->data = $state;
    }

    /** Validate the journal key, attempt, schedule and replay metadata before recovery. */
    private static function valid_event( mixed $id, mixed $event ): bool {
        return is_string( $id ) && preg_match( '/^[0-9a-f]{64}$/D', $id ) && is_array( $event )
            && is_int( $event['timestamp'] ?? null ) && is_string( $event['hook'] ?? null )
            && is_string( $event['key'] ?? null ) && preg_match( '/^[0-9a-f]{32}$/D', $event['key'] )
            && is_string( $event['args'] ?? null ) && is_bool( $event['replayable'] ?? null )
            && is_int( $event['attempts'] ?? null ) && $event['attempts'] >= 1
            && is_string( $event['attempt_id'] ?? null ) && preg_match( '/^[0-9a-f]{32}$/D', $event['attempt_id'] )
            && array_key_exists( 'next_retry_at', $event ) && ( null === $event['next_retry_at'] || is_int( $event['next_retry_at'] ) )
            && array_key_exists( 'schedule', $event ) && ( false === $event['schedule'] || is_string( $event['schedule'] ) )
            && in_array( $event['state'] ?? null, array( 'prepared', 'running', 'uncertain', 'failed' ), true )
            && in_array( $event['schedule_state'] ?? null, array( 'original', 'rescheduling', 'rescheduled', 'removing', 'removed' ), true )
            && self::valid_times( $event['future_before'] ?? null ) && self::valid_times( $event['future_after'] ?? null );
    }

    /** Accept at most 16 integer timestamps per recurrence snapshot. */
    private static function valid_times( mixed $times ): bool {
        return is_array( $times ) && count( $times ) <= 16 && count( $times ) === count( array_filter( $times, 'is_int' ) );
    }

    /** Require the source, timestamp and integer counters needed to recover an interrupted run. */
    private static function valid_run( mixed $run ): bool {
        return is_array( $run ) && is_string( $run['timestamp'] ?? null ) && is_string( $run['ran_via'] ?? null )
            && is_int( $run['attempted'] ?? null ) && is_int( $run['succeeded'] ?? null )
            && is_int( $run['failed'] ?? null ) && is_int( $run['uncertain'] ?? null );
    }

    /**
     * Read at most 64 KiB of legacy status. Return an empty summary when neither location is usable.
     *
     * @return array<string,mixed>
     */
    private function legacy(): array {
        $root = rtrim( ABSPATH, '/\\' );
        foreach ( array( dirname( $root ) . '/nginx/.cron_status.json', WP_CONTENT_DIR . '/nginx-custom/.cron_status.json' ) as $path ) {
            if ( is_file( $path ) && ! is_link( $path ) ) {
                $raw = @file_get_contents( $path, false, null, 0, 65536 );
                $value = is_string( $raw ) ? json_decode( $raw, true, 16 ) : null;
                if ( is_array( $value ) ) {
                    return self::summary_fields( $value );
                }
            }
        }
        return array();
    }

    /**
     * Project nonnegative totals and at most 20 history entries without retaining event arguments.
     *
     * @return array<string,mixed>
     */
    private static function summary_fields( array $stored ): array {
        $out = self::summary_row( $stored );
        $out['last_run'] = $out['timestamp'];
        foreach ( array( 'total_runs', 'total_events_processed', 'avg_duration_ms', 'avg_cpu_ms', 'avg_memory_mb', 'unresolved' ) as $field ) {
            $out[ $field ] = max( 0, is_numeric( $stored[ $field ] ?? null ) ? $stored[ $field ] + 0 : 0 );
        }
        $history = isset( $stored['history'] ) && is_array( $stored['history'] ) ? $stored['history'] : array();
        $out['history'] = array_map( array( self::class, 'summary_row' ), array_filter( array_slice( $history, 0, 20 ), 'is_array' ) );
        $out['blocked_count'] = is_int( $stored['blocked_count'] ?? null ) ? max( 0, $stored['blocked_count'] ) : 0;
        $out['blocked'] = self::blocked_rows( $stored['blocked'] ?? array() );
        return $out;
    }

    /**
     * Keep at most ten safe hook labels with their due times and known rejection reasons.
     *
     * @return list<array{hook:string,scheduled_at:int,reason:string}>
     */
    private static function blocked_rows( mixed $rows ): array {
        $reported = array();
        foreach ( is_array( $rows ) ? array_slice( $rows, 0, self::MAX_BLOCKED_LABELS ) : array() as $row ) {
            if ( ! is_array( $row ) || ! is_string( $row['hook'] ?? null ) || ! is_int( $row['scheduled_at'] ?? null )
                || ! in_array( $row['reason'] ?? null, array( 'event_shape', 'arguments_limit', 'argument_identity' ), true ) ) {
                continue;
            }
            $reported[] = array( 'hook' => LeanStack_Cron_Runner::safe_hook( $row['hook'], hash( 'sha256', $row['hook'] ) ),
                'scheduled_at' => $row['scheduled_at'], 'reason' => $row['reason'] );
        }
        return $reported;
    }

    /**
     * Normalize a single public history entry and discard private or unknown fields.
     *
     * @return array<string,mixed>
     */
    private static function summary_row( array $row ): array {
        $status = $row['status'] ?? 'active';
        $source = $row['ran_via'] ?? 'systemd_timer';
        $time = $row['timestamp'] ?? $row['last_run'] ?? null;
        $out = array(
            'status'    => in_array( $status, array( 'ok', 'failed', 'review_required', 'completed', 'active' ), true ) ? $status : 'active',
            'ran_via'   => in_array( $source, array( 'wp_dashboard', 'ls-cron-queue', 'systemd_timer' ), true ) ? $source : 'systemd_timer',
            'timestamp' => is_string( $time ) && preg_match( '/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:Z|\+00:00)$/D', $time ) ? $time : null,
            'oldest_due_at' => is_int( $row['oldest_due_at'] ?? null ) ? $row['oldest_due_at'] : null,
            'review_action' => in_array( $row['review_action'] ?? null, array( 'retry', 'acknowledge' ), true ) ? $row['review_action'] : null,
            'occurrence_id' => self::public_id( $row['occurrence_id'] ?? null, 64 ),
            'attempt_id' => self::public_id( $row['attempt_id'] ?? null, 32 ),
        );
        foreach ( array( 'duration_ms', 'cpu_ms', 'memory_mb', 'events_processed', 'attempted', 'succeeded', 'failed', 'uncertain' ) as $field ) {
            $out[ $field ] = max( 0, is_numeric( $row[ $field ] ?? null ) ? $row[ $field ] + 0 : 0 );
        }
        return $out;
    }

    /** Return the exact lowercase hexadecimal identifier or null for a malformed value. */
    private static function public_id( mixed $id, int $length ): ?string {
        return is_string( $id ) && strlen( $id ) === $length && ! preg_match( '/[^0-9a-f]/', $id ) ? $id : null;
    }

    /**
     * Check count and total retained payload before taking ownership of another event.
     *
     * @param array<string,mixed> $event Candidate claim including the encoded payload.
     */
    public function can_claim( array $event ): bool {
        $bytes = strlen( $event['args'] );
        foreach ( $this->data['pending'] as $held ) {
            $bytes += strlen( $held['args'] );
        }
        return count( $this->data['pending'] ) < self::MAX_PENDING && $bytes <= self::MAX_PAYLOAD_BYTES
            && strlen( json_encode( $this->data, JSON_THROW_ON_ERROR ) ) < self::MAX_STATE - self::GROWTH_RESERVE;
    }

    /** Publish and sync one complete journal image before a corresponding side effect. */
    public function save(): void {
        $payload = json_encode( $this->data, JSON_THROW_ON_ERROR );
        if ( strlen( $payload ) > self::MAX_STATE ) {
            throw new RuntimeException( 'state_size' );
        }
        $path = $this->directory . '/journal.json';
        clearstatcache( true, $path );
        if ( file_exists( $path ) || is_link( $path ) ) {
            $this->check_file( $path );
        }
        $temporary = $this->directory . '/.journal-next';
        $stream = null;
        $old = umask( 0077 );
        try {
            clearstatcache( true, $temporary );
            if ( file_exists( $temporary ) || is_link( $temporary ) ) {
                $this->check_file( $temporary );
                if ( ! @unlink( $temporary ) ) {
                    throw new RuntimeException( 'state_write' );
                }
            }
            $stream = @fopen( $temporary, 'x' );
            if ( ! $stream || strlen( $payload ) !== @fwrite( $stream, $payload ) || ! @fflush( $stream ) || ! @fsync( $stream )
                || ! @rename( $temporary, $path ) ) {
                throw new RuntimeException( 'state_write' );
            }
            self::sync_directory( $this->directory );
        } finally {
            umask( $old );
            if ( is_resource( $stream ) ) {
                fclose( $stream );
            }
        }
    }

    /** Sync journal directory changes or throw before the next side effect. */
    private static function sync_directory( string $path ): void {
        $directory = @fopen( $path, 'r' );
        if ( ! $directory ) {
            throw new RuntimeException( 'state_sync' );
        }
        try {
            if ( ! @fsync( $directory ) ) {
                throw new RuntimeException( 'state_sync' );
            }
        } finally {
            fclose( $directory );
        }
    }

    /** Convert an interrupted owner into durable unresolved outcomes before claiming anything. */
    public function recover(): void {
        if ( null === $this->data['run'] ) {
            return;
        }
        $run = $this->data['run'];
        foreach ( $this->data['pending'] as &$event ) {
            if ( in_array( $event['state'], array( 'prepared', 'running' ), true ) ) {
                $event['state'] = 'uncertain';
                $event['next_retry_at'] = null;
                ++$run['uncertain'];
            }
        }
        unset( $event );
        $this->data['run'] = $run;
        $this->finish( $run['uncertain'] ? 'review_required' : 'failed',
            array( 'duration_ms' => 0, 'cpu_ms' => 0, 'memory_mb' => 0 ) );
    }

    /**
     * Record the start before reading or acting on the due queue.
     *
     * @param array<string,string> $review Optional review action and occurrence and attempt IDs.
     */
    public function begin( string $source, array $review = array() ): void {
        $this->data['run'] = array( 'timestamp' => gmdate( 'Y-m-d\TH:i:s\Z' ), 'ran_via' => $source,
            'attempted' => 0, 'succeeded' => 0, 'failed' => 0, 'uncertain' => 0, 'oldest_due_at' => null ) + $review;
        $this->save();
    }

    /** Record a bounded diagnosis for an occurrence left intact in the native queue. */
    public function block( string $hook, string $id, int $timestamp, string $reason ): bool {
        $run =& $this->data['run'];
        $run['blocked_count'] = ( $run['blocked_count'] ?? 0 ) + 1;
        if ( count( $run['blocked'] ?? array() ) < self::MAX_BLOCKED_LABELS ) {
            $run['blocked'][] = array( 'hook' => LeanStack_Cron_Runner::safe_hook( $hook, $id ),
                'scheduled_at' => $timestamp, 'reason' => $reason );
        }
        return true;  // The next independent occurrence can still be claimed.
    }

    /**
     * Keep legacy aggregate fields while counting only callbacks that returned.
     *
     * @param array{duration_ms:float,cpu_ms:float,memory_mb:float} $metrics Resource use for this run.
     * @return array<string,mixed> Latest run with unresolved count.
     */
    public function finish( string $status, array $metrics ): array {
        $summary = self::summary_fields( $this->data['summary'] );
        $latest = $this->data['run'] + $metrics + array( 'status' => $status );
        $latest['events_processed'] = $latest['succeeded'];
        $history = array_slice( array_merge( array( self::summary_row( $latest ) ), $summary['history'] ), 0, 20 );
        $latest += isset( $latest['review_action'] )
            ? array_intersect_key( $summary, array( 'blocked' => true, 'blocked_count' => true ) )
            : array( 'blocked' => array(), 'blocked_count' => 0 );
        $this->data['summary'] = $latest + array( 'last_run' => $latest['timestamp'], 'history' => $history,
            'total_runs' => $summary['total_runs'] + 1,
            'total_events_processed' => $summary['total_events_processed'] + $latest['succeeded'] );
        foreach ( array_keys( $metrics ) as $field ) {
            $this->data['summary']['avg_' . $field] = round( array_sum( array_column( $history, $field ) ) / count( $history ), 2 );
        }
        $this->data['run'] = null;
        $this->save();
        return $latest + array( 'unresolved' => count( $this->data['pending'] ) );
    }

    /**
     * Export a sanitized snapshot without exposing retained payloads, paths, or exception text.
     *
     * @return array<string,mixed> Public history, counters and pending review labels.
     */
    public function status(): array {
        $main = self::summary_fields( $this->data['summary'] );
        $pending = array();
        foreach ( $this->data['pending'] as $id => $event ) {
            $state = $event['state'];
            $pending[] = array( 'occurrence_id' => $id, 'attempt_id' => $event['attempt_id'],
                'hook' => LeanStack_Cron_Runner::safe_hook( $event['hook'], $id ), 'scheduled_at' => $event['timestamp'],
                'state' => $state, 'attempts' => $event['attempts'], 'next_retry_at' => $event['next_retry_at'],
                'can_retry' => $event['replayable'],
                'can_acknowledge' => 'removed' === $event['schedule_state'] || ! empty( $event['replayable'] ) );
        }
        if ( $pending || $main['blocked_count'] ) {
            $main['status'] = 'review_required';
        }
        $main['unresolved'] = count( $pending );
        $main['pending'] = $pending;
        return $main;
    }
}

/** Coordinates one managed cron request using WordPress's own event API. */
final class LeanStack_Cron_Runner {
    private const RETRY_DELAYS = array( 1 => 60, 2 => 300 );
    private LeanStack_Cron_State $state;
    private int $started;
    private array $usage;

    /** Capture resource usage before acquiring the site lease. */
    public function __construct() {
        $this->state = new LeanStack_Cron_State();
        $this->started = hrtime( true );
        $this->usage = function_exists( 'getrusage' ) ? ( getrusage() ?: array() ) : array();
    }

    /** Keep hook labels bounded. Arbitrary hook strings are represented by the occurrence ID. */
    public static function safe_hook( string $hook, string $id ): string {
        return preg_match( '/^[A-Za-z0-9_.:-]{1,96}$/D', $hook ) ? $hook : 'hook-' . substr( $id, 0, 12 );
    }

    /**
     * Acquire once, recover prior ownership and dispatch either due work or a deliberate action.
     *
     * @return array<string,mixed> Public outcome with counts, timing and oldest due time.
     */
    public function run( string $source, ?string $action = null, string $attempt_id = '' ): array {
        try {
            if ( ! $this->state->acquire() ) {
                return self::result( array( 'status' => 'busy' ) );
            }
            if ( function_exists( 'wp_raise_memory_limit' ) ) {
                wp_raise_memory_limit( 'cron' );
            }
            if ( ! defined( 'DOING_CRON' ) ) {
                define( 'DOING_CRON', true );
            }
            $this->state->load();
            $this->state->recover();
            if ( null !== $action ) {
                return $this->review( $source, $action, $attempt_id );
            }
            $this->state->begin( $source );
            $complete = $this->dispatch();
            $clean = $complete && ! $this->state->data['pending'] && empty( $this->state->data['run']['blocked_count'] );
            return $this->finish( $clean ? 'ok' : 'review_required' );
        } finally {
            $this->state->close();
        }
    }

    /** Retry eligible claims, then scan due jobs. Stop on claim limits and throw if WordPress cannot supply the queue. */
    private function dispatch(): bool {
        foreach ( $this->state->data['pending'] as $id => $event ) {
            if ( $this->auto_eligible( $event ) ) {
                $this->replay( $id, $event );
            }
        }
        $now = microtime( true );
        $jobs = wp_get_ready_cron_jobs();
        if ( ! is_array( $jobs ) ) {
            throw new RuntimeException( 'due_jobs_unavailable' );
        }
        foreach ( $jobs as $timestamp => $hooks ) {
            if ( $timestamp > $now ) {
                continue;
            }
            foreach ( $hooks as $hook => $events ) {
                foreach ( $events as $key => $data ) {
                    if ( ! $this->claim( (int) $timestamp, (string) $hook, (string) $key, $data ) ) {
                        return false;
                    }
                }
            }
        }
        return true;
    }

    /** Check the WordPress occurrence and save its claim before dispatch. False stops further claims for this run. */
    private function claim( int $timestamp, string $hook, string $key, mixed $data ): bool {
        $run =& $this->state->data['run'];
        $run['oldest_due_at'] = min( $run['oldest_due_at'] ?? $timestamp, $timestamp );
        $id = hash( 'sha256', $timestamp . "\0" . $hook . "\0" . $key );
        if ( isset( $this->state->data['pending'][ $id ] ) ) {
            return true;  // A removed or untouched original is already held for review.
        }
        $schedule = $data['schedule'] ?? false;
        if ( $timestamp <= 0 || strlen( $hook ) > 256 || ! is_array( $data ) || ! is_array( $data['args'] ?? null )
            || ( false !== $schedule && ( ! is_string( $schedule ) || strlen( $schedule ) > 128 ) ) ) {
            return $this->state->block( $hook, $id, $timestamp, 'event_shape' );
        }
        $args = $data['args'];
        try {
            $serialized = serialize( $args );
        } catch ( Throwable $ignored ) {
            return $this->state->block( $hook, $id, $timestamp, 'argument_identity' );
        }
        if ( strlen( $serialized ) > 65536 ) {
            return $this->state->block( $hook, $id, $timestamp, 'arguments_limit' );
        }
        if ( ! hash_equals( $key, md5( $serialized ) ) ) {
            return $this->state->block( $hook, $id, $timestamp, 'argument_identity' );
        }
        $event = array( 'timestamp' => $timestamp, 'hook' => $hook, 'key' => $key, 'args' => base64_encode( $serialized ),
            'schedule' => $schedule,
            'state' => 'prepared', 'schedule_state' => 'original', 'attempts' => 1,
            'attempt_id' => bin2hex( random_bytes( 16 ) ), 'next_retry_at' => null,
            'future_before' => array(), 'future_after' => array(), 'replayable' => self::safe_args( $args ) );
        if ( ! $this->state->can_claim( $event ) ) {
            return false;
        }
        if ( ! self::original_present( $event, $args ) ) {
            return true;  // A previous callback may have unscheduled this snapshot entry.
        }
        $this->state->data['pending'][ $id ] = $event;
        ++$run['attempted'];
        $this->state->save();
        $this->perform( $id, $args );
        return true;
    }

    /** Allow only null, scalars and arrays nested at most 32 levels for replay. */
    private static function safe_args( mixed $value, int $depth = 0 ): bool {
        if ( $depth > 32 ) {
            return false;
        }
        if ( is_null( $value ) || is_scalar( $value ) ) {
            return true;
        }
        if ( ! is_array( $value ) ) {
            return false;
        }
        foreach ( $value as $entry ) {
            if ( ! self::safe_args( $entry, $depth + 1 ) ) {
                return false;
            }
        }
        return true;
    }

    /**
     * Verify the original serialized bytes without loading classes. Return null when replay would change them.
     *
     * @return array<array-key,mixed>|null
     */
    private static function args( array $event ): ?array {
        if ( empty( $event['replayable'] ) ) {
            return null;
        }
        $serialized = base64_decode( $event['args'], true );
        if ( false === $serialized || ! hash_equals( $event['key'], md5( $serialized ) ) ) {
            return null;
        }
        $args = @unserialize( $serialized, array( 'allowed_classes' => false, 'max_depth' => 32 ) );
        return is_array( $args ) && self::safe_args( $args ) && serialize( $args ) === $serialized ? $args : null;
    }

    /** Check that the original job still exists. Throw if its time or schedule changed. */
    private static function original_present( array $event, array $args ): bool {
        $original = wp_get_scheduled_event( $event['hook'], $args, $event['timestamp'] );
        if ( false === $original ) {
            return false;
        }
        if ( ! is_object( $original ) || ( $original->timestamp ?? null ) !== $event['timestamp']
            || ( $original->schedule ?? null ) !== $event['schedule'] ) {
            throw new RuntimeException( 'original_occurrence_changed' );
        }
        return true;
    }

    /**
     * Collect matching successor times in order. Null means more than 16 candidates.
     *
     * @return list<int>|null
     */
    private static function future( array $event ): ?array {
        $times = array();
        foreach ( _get_cron_array() as $timestamp => $hooks ) {
            $entry = $hooks[ $event['hook'] ][ $event['key'] ] ?? null;
            if ( $timestamp > $event['timestamp'] && is_array( $entry ) && $entry['schedule'] === $event['schedule'] ) {
                $times[] = (int) $timestamp;
                if ( count( $times ) > 16 ) {
                    return null;
                }
            }
        }
        sort( $times, SORT_NUMERIC );
        return $times;
    }

    /** Check whether a recorded successor still has the expected schedule in WordPress. */
    private static function recurrence_exists( array $event, array $args ): bool {
        foreach ( $event['future_after'] as $time ) {
            $scheduled = wp_get_scheduled_event( $event['hook'], $args, $time );
            if ( is_object( $scheduled ) && $scheduled->schedule === $event['schedule'] ) {
                return true;
            }
        }
        return false;
    }

    /** Persist scheduling intent and reconcile a lost acknowledgement. Refuse ambiguous successors. */
    private function reschedule( array &$event, array $args ): bool {
        if ( 'rescheduled' === $event['schedule_state'] || 'removing' === $event['schedule_state'] ) {
            return self::recurrence_exists( $event, $args );
        }
        $before = self::future( $event );
        if ( null === $before ) {
            return false;
        }
        if ( 'rescheduling' === $event['schedule_state'] && $before !== $event['future_before'] ) {
            $added = array_values( array_diff( $before, $event['future_before'] ) );
            if ( count( $added ) !== 1 || array_diff( $event['future_before'], $before ) || $added[0] <= time() ) {
                return false;
            }
            // Reconcile the exact successor observed after a lost reschedule acknowledgement.
            $event['future_after'] = $added;
            $event['schedule_state'] = 'rescheduled';
            $this->state->save();
            return true;
        }
        $event['future_before'] = $before;
        $event['schedule_state'] = 'rescheduling';
        $this->state->save();
        $result = wp_reschedule_event( $event['timestamp'], $event['schedule'], $event['hook'], $args, true );
        $event['future_after'] = self::future( $event ) ?? array();
        if ( true !== $result ) {
            return false;
        }
        return $this->record_successor( $event );
    }

    /** Record one new occurrence or retain existing future times. Return false for missing or conflicting evidence. */
    private function record_successor( array &$event ): bool {
        $new_occurrences = array_values( array_diff( $event['future_after'], $event['future_before'] ) );
        if ( count( $new_occurrences ) > 1 ) {
            return false;
        }
        $event['future_after'] = $new_occurrences ?: array_values( array_filter( $event['future_after'], static function ( $time ) {
            return $time >= time();
        } ) );
        if ( ! $event['future_after'] ) {
            return false;
        }
        $event['schedule_state'] = 'rescheduled';
        $this->state->save();
        return true;
    }

    /** Verify recurrence and removal before callback entry. Leave an unconfirmed transition for review. */
    private function prepare( array &$event, array $args ): bool {
        if ( 'removed' === $event['schedule_state'] ) {
            return ! self::original_present( $event, $args );
        }
        if ( $event['schedule'] && ! $this->reschedule( $event, $args ) ) {
            return false;
        }
        if ( self::original_present( $event, $args ) ) {
            $event['schedule_state'] = 'removing';
            $this->state->save();
            if ( true !== wp_unschedule_event( $event['timestamp'], $event['hook'], $args, true )
                || self::original_present( $event, $args ) ) {
                return false;
            }
        } elseif ( 'removing' !== $event['schedule_state'] ) {
            return false;
        }
        $event['schedule_state'] = 'removed';
        $this->state->save();
        return true;
    }

    /** Journal callback entry, then release the claim only after a normal return. False leaves a pending attempt. */
    private function perform( string $id, array $args ): bool {
        $event =& $this->state->data['pending'][ $id ];
        if ( ! $this->prepare( $event, $args ) ) {
            return $this->failure( $event, false );
        }
        $event['state'] = 'running';
        $this->state->save();
        try {
            do_action_ref_array( $event['hook'], $args );
        } catch ( Throwable $ignored ) {
            return $this->failure( $event, true );
        }
        unset( $this->state->data['pending'][ $id ] );
        ++$this->state->data['run']['succeeded'];
        $this->state->save();
        return true;
    }

    /** Persist failure before entry or uncertainty after entry. Schedule only opted-in retries and return false. */
    private function failure( array &$event, bool $callback_entered ): bool {
        $event['state'] = $callback_entered ? 'uncertain' : 'failed';
        $field = $event['state'];
        ++$this->state->data['run'][ $field ];
        $event['next_retry_at'] = null;
        if ( $callback_entered && isset( self::RETRY_DELAYS[ $event['attempts'] ] ) && self::idempotent( $event['hook'] ) ) {
            $event['next_retry_at'] = time() + self::RETRY_DELAYS[ $event['attempts'] ];
        }
        $this->state->save();
        return false;
    }

    /** Require explicit filter approval before retrying a hook automatically. */
    private static function idempotent( string $hook ): bool {
        return true === apply_filters( 'leanstack_cron_idempotent_hook', false, $hook );
    }

    /** Require a due retry, a removed original and remaining attempts for an opted-in hook. */
    private function auto_eligible( array $event ): bool {
        return 'uncertain' === $event['state'] && 'removed' === $event['schedule_state']
            && is_int( $event['next_retry_at'] ?? null ) && $event['next_retry_at'] <= time()
            && isset( self::RETRY_DELAYS[ $event['attempts'] ] ) && self::idempotent( $event['hook'] );
    }

    /** Issue a fresh attempt ID before retrying a safe payload. Return false if replay cannot complete. */
    private function replay( string $id, array $event ): bool {
        $args = self::args( $event );
        if ( null === $args ) {
            return false;
        }
        $event['attempt_id'] = bin2hex( random_bytes( 16 ) );
        ++$event['attempts'];
        $event['state'] = 'prepared';
        $event['next_retry_at'] = null;
        $this->state->data['pending'][ $id ] = $event;
        ++$this->state->data['run']['attempted'];
        $run =& $this->state->data['run'];
        $run['oldest_due_at'] = min( $run['oldest_due_at'] ?? $event['timestamp'], $event['timestamp'] );
        $this->state->save();
        return $this->perform( $id, $args );
    }

    /**
     * Apply a review action to the current attempt only. Return stale for a superseded token.
     *
     * @return array<string,mixed> Public outcome with counts, timing and oldest due time.
     */
    private function review( string $source, string $action, string $token ): array {
        foreach ( $this->state->data['pending'] as $id => $event ) {
            if ( ! hash_equals( $event['attempt_id'], $token ) ) {
                continue;
            }
            $this->state->begin( $source, array( 'review_action' => $action, 'occurrence_id' => $id, 'attempt_id' => $token ) );
            if ( 'acknowledge' === $action ) {
                return $this->finish( $this->acknowledge( $id, $event ) ? 'ok' : 'review_required' );
            }
            return $this->finish( $this->replay( $id, $event ) ? 'ok' : 'review_required' );
        }
        return self::result( array( 'status' => 'stale' ) );
    }

    /** Release a reviewed claim without invoking the callback. Refuse an unconfirmed queue transition. */
    private function acknowledge( string $id, array $event ): bool {
        $args = self::args( $event );
        $original = _get_cron_array()[ $event['timestamp'] ][ $event['hook'] ][ $event['key'] ] ?? null;
        if ( ( 'removed' !== $event['schedule_state'] || null !== $original )
            && ( null === $args || ! $this->prepare( $this->state->data['pending'][ $id ], $args ) ) ) {
            return false;
        }
        unset( $this->state->data['pending'][ $id ] );
        $this->state->save();
        return true;
    }

    /**
     * Persist elapsed and CPU milliseconds and peak memory in MiB, then return the public report.
     *
     * @return array<string,mixed> Public outcome with counts, timing and oldest due time.
     */
    private function finish( string $status ): array {
        $elapsed = max( 0, hrtime( true ) - $this->started );
        $used = function_exists( 'getrusage' ) ? ( getrusage() ?: array() ) : array();
        $cpu = 0;
        foreach ( array( 'ru_utime', 'ru_stime' ) as $field ) {
            $cpu += ( ( $used[ "$field.tv_sec" ] ?? 0 ) - ( $this->usage[ "$field.tv_sec" ] ?? 0 ) ) * 1000
                + ( ( $used[ "$field.tv_usec" ] ?? 0 ) - ( $this->usage[ "$field.tv_usec" ] ?? 0 ) ) / 1000;
        }
        $metrics = array( 'duration_ms' => round( $elapsed / 1000000, 2 ), 'cpu_ms' => round( max( 0, $cpu ), 2 ),
            'memory_mb' => round( memory_get_peak_usage( true ) / 1048576, 2 ) );
        return self::result( $this->state->finish( $status, $metrics ) );
    }

    /**
     * Project the fixed public result, including equivalent metric and clock fields for host callers.
     *
     * @param array<string,mixed> $result Partial run outcome.
     * @return array<string,mixed> Public outcome with counts, timing and oldest due time.
     */
    public static function result( array $result ): array {
        $result += array( 'attempted' => 0, 'succeeded' => 0, 'failed' => 0, 'uncertain' => 0, 'unresolved' => 0,
            'oldest_due_at' => null, 'duration_ms' => 0, 'cpu_ms' => 0, 'memory_mb' => 0 );
        $result['metrics'] = array_intersect_key( $result, array_flip( array( 'duration_ms', 'cpu_ms', 'memory_mb' ) ) );
        $result['clock'] = array( 'finished_at' => time(), 'oldest_due_at' => $result['oldest_due_at'] );
        return $result;
    }
}

/**
 * Run the authenticated dashboard or host request through the same site owner.
 *
 * @return array<string,mixed> Public outcome with counts, timing and oldest due time.
 */
function leanstack_run_due_cron( string $source ): array {
    $source = in_array( $source, array( 'host', 'ls-cron-queue' ), true ) ? 'ls-cron-queue' : 'wp_dashboard';
    return leanstack_cron_execute( $source );
}

/**
 * Read private state and legacy history without acquiring a lease or modifying files.
 *
 * @return array<string,mixed> Sanitized state or a failure status.
 */
function leanstack_cron_status(): array {
    try {
        $state = new LeanStack_Cron_State();
        $state->load();
        return $state->status();
    } catch ( Throwable $ignored ) {
        return array( 'status' => 'failed', 'pending' => array() );
    }
}

/**
 * Start an explicit replay after the bridge has authenticated and validated the operator request.
 *
 * @return array<string,mixed> Public outcome with counts, timing and oldest due time.
 */
function leanstack_cron_retry( string $attempt_id ): array {
    return leanstack_cron_execute( 'wp_dashboard', 'retry', $attempt_id );
}

/**
 * Release a reconciled occurrence after the bridge has authenticated the operator request.
 *
 * @return array<string,mixed> Public outcome with counts, timing and oldest due time.
 */
function leanstack_cron_acknowledge( string $attempt_id ): array {
    return leanstack_cron_execute( 'wp_dashboard', 'acknowledge', $attempt_id );
}

/**
 * Suppress plugin output and exception details across every managed execution path.
 *
 * @return array<string,mixed> Public outcome with counts, timing and oldest due time.
 */
function leanstack_cron_execute( string $source, ?string $action = null, string $attempt_id = '' ): array {
    $buffer = ob_get_level();
    ob_start( static function () { return ''; }, 4096 );
    $display = ini_get( 'display_errors' );
    $log = ini_get( 'log_errors' );
    ini_set( 'display_errors', '0' );
    ini_set( 'log_errors', '0' );
    try {
        return ( new LeanStack_Cron_Runner() )->run( $source, $action, $attempt_id );
    } catch ( Throwable $ignored ) {
        return LeanStack_Cron_Runner::result( array( 'status' => 'failed' ) );
    } finally {
        while ( ob_get_level() > $buffer ) {
            if ( ! @ob_end_clean() ) {
                break;
            }
        }
        ini_set( 'display_errors', (string) $display );
        ini_set( 'log_errors', (string) $log );
    }
}
