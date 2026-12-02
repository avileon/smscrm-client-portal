<?php
/**
 * Plugin Name: INSFM Client Portal (smscrm bridge)
 * Description: אזור אישי ללקוחות – צפייה בפוליסות. האתר מייצר בקשות בתור, הסוכן במחשב Windows שולף מ-smscrm ומחזיר תשובה. שורטקוד: [insfm_client_portal]
 * Version: 0.1.1
 * Author: Avi
 * Requires PHP: 7.4
 */
if (!defined('ABSPATH')) exit;

final class INSFM_Client_Portal {
    const NS        = 'insfm-portal/v1';
    const OPT       = 'insfm_portal_settings';
    const QUEUE     = 'insfm_portal_queue';   // option: list of pending job ids
    const JOB_TTL   = 300;                    // seconds a job (and its result) lives
    const RATE_MAX  = 8;                      // lookups per IP per window
    const RATE_WIN  = 600;
    const PATH      = 'my-policies';           // portal URL: /my-policies/

    public static function init() {
        register_activation_hook(__FILE__, [__CLASS__, 'activate']);
        add_action('rest_api_init', [__CLASS__, 'routes']);
        add_action('admin_menu', [__CLASS__, 'menu']);
        add_action('admin_init', [__CLASS__, 'register_settings']);
        add_action('init', function () { add_rewrite_tag('%insfm-portal%', '1'); });
        add_action('init', [__CLASS__, 'serve_portal'], 0);
        add_shortcode('insfm_client_portal', [__CLASS__, 'shortcode']);
    }

    public static function activate() {
        $s = get_option(self::OPT, []);
        if (empty($s['agent_key'])) $s['agent_key'] = wp_generate_password(48, false, false);
        if (!isset($s['agent_phone'])) $s['agent_phone'] = '';
        update_option(self::OPT, $s, false);
        add_option(self::QUEUE, [], '', 'no');
    }

    private static function s($k) { $s = get_option(self::OPT, []); return $s[$k] ?? ''; }

    /* ------------------------------------------------------------ REST */
    public static function routes() {
        register_rest_route(self::NS, '/lookup', [
            'methods' => 'POST', 'permission_callback' => '__return_true', 'callback' => [__CLASS__, 'create_job'],
        ]);
        register_rest_route(self::NS, '/lookup/(?P<job>[a-zA-Z0-9]{20,40})', [
            'methods' => 'GET', 'permission_callback' => '__return_true', 'callback' => [__CLASS__, 'job_status'],
        ]);
        register_rest_route(self::NS, '/agent/jobs', [
            'methods' => 'GET', 'permission_callback' => [__CLASS__, 'is_agent'], 'callback' => [__CLASS__, 'agent_jobs'],
        ]);
        register_rest_route(self::NS, '/agent/jobs/(?P<job>[a-zA-Z0-9]{20,40})', [
            'methods' => 'POST', 'permission_callback' => [__CLASS__, 'is_agent'], 'callback' => [__CLASS__, 'agent_result'],
        ]);
    }

    public static function is_agent(WP_REST_Request $r) {
        $key = (string) $r->get_header('x-agent-key');
        $exp = (string) self::s('agent_key');
        return $exp !== '' && hash_equals($exp, $key);
    }

    private static function valid_il_id($raw) {
        $d = preg_replace('/\D/', '', (string) $raw);
        if ($d === '' || strlen($d) > 9) return null;
        $d = str_pad($d, 9, '0', STR_PAD_LEFT);
        $sum = 0;
        for ($i = 0; $i < 9; $i++) { $n = (int) $d[$i] * (($i % 2) + 1); $sum += $n > 9 ? $n - 9 : $n; }
        return $sum % 10 === 0 ? $d : null;
    }

    private static function rate_ok() {
        $ip  = $_SERVER['REMOTE_ADDR'] ?? '0';
        $key = 'insfm_rl_' . md5($ip . wp_salt());
        $n   = (int) get_transient($key);
        if ($n >= self::RATE_MAX) return false;
        set_transient($key, $n + 1, self::RATE_WIN);
        return true;
    }

    public static function create_job(WP_REST_Request $r) {
        if (!self::rate_ok()) return new WP_REST_Response(['error' => 'יותר מדי ניסיונות. נסו שוב בעוד מספר דקות'], 429);
        $id = self::valid_il_id($r->get_param('id'));
        $p4 = preg_replace('/\D/', '', (string) $r->get_param('phone4'));
        if (!$id)                  return new WP_REST_Response(['error' => 'מספר תעודת זהות לא תקין'], 400);
        if (strlen($p4) !== 4)     return new WP_REST_Response(['error' => 'יש להזין 4 ספרות'], 400);

        $job   = wp_generate_password(32, false, false);
        $token = wp_generate_password(32, false, false);
        set_transient('insfm_job_' . $job, [
            'status' => 'pending', 'id_number' => $id, 'phone4' => $p4,
            'token'  => wp_hash($token), 'created' => time(),
        ], self::JOB_TTL);

        $q = (array) get_option(self::QUEUE, []);
        $q = array_values(array_filter($q, function ($j) { return get_transient('insfm_job_' . $j) !== false; }));
        $q[] = $job;
        update_option(self::QUEUE, array_slice($q, -200), false);

        return ['job' => $job, 'token' => $token];
    }

    public static function job_status(WP_REST_Request $r) {
        nocache_headers();
        $job = $r['job'];
        $d   = get_transient('insfm_job_' . $job);
        if (!$d || !hash_equals($d['token'], wp_hash((string) $r->get_param('token')))) {
            return new WP_REST_Response(['status' => 'error', 'error' => 'הבקשה פגה. נסו שוב'], 404);
        }
        if ($d['status'] !== 'done') return ['status' => 'pending'];
        delete_transient('insfm_job_' . $job);  // one-time read: personal data does not linger on the site
        return ['status' => 'done', 'result' => $d['result']];
    }

    public static function agent_jobs() {
        $q = (array) get_option(self::QUEUE, []);
        $out = [];
        foreach ($q as $job) {
            $d = get_transient('insfm_job_' . $job);
            if ($d && $d['status'] === 'pending') {
                $d['status'] = 'taken';
                set_transient('insfm_job_' . $job, $d, self::JOB_TTL);
                $out[] = ['job' => $job, 'id_number' => $d['id_number'], 'phone4' => $d['phone4']];
            }
        }
        update_option(self::QUEUE, [], false);
        return ['jobs' => $out];
    }

    public static function agent_result(WP_REST_Request $r) {
        $job = $r['job'];
        $d   = get_transient('insfm_job_' . $job);
        if (!$d) return new WP_REST_Response(['error' => 'expired'], 404);
        $result = $r->get_param('result');
        $d = ['status' => 'done', 'token' => $d['token'], 'result' => is_array($result) ? $result : ['ok' => false]];
        set_transient('insfm_job_' . $job, $d, 120);  // ID number no longer stored
        return ['ok' => true];
    }

    /* ------------------------------------------------------------ portal page */
    public static function serve_portal() {
        $path = trim((string) parse_url($_SERVER['REQUEST_URI'] ?? '', PHP_URL_PATH), '/');
        if ($path !== self::PATH && !isset($_GET['insfm-portal'])) return;
        status_header(200);
        nocache_headers();
        header('X-Robots-Tag: noindex, nofollow');
        header('X-Frame-Options: SAMEORIGIN');
        header('Content-Type: text/html; charset=utf-8');
        $html = file_get_contents(__DIR__ . '/portal.html');
        $cfg  = wp_json_encode([
            'restBase'   => esc_url_raw(rest_url(self::NS)),
            'agentPhone' => preg_replace('/\D/', '', (string) self::s('agent_phone')),
        ]);
        echo str_replace('</head>', "<script>window.INSFM_PORTAL={$cfg};</script>\n</head>", $html);
        exit;
    }

    public static function shortcode($atts) {
        $a   = shortcode_atts(['height' => '1000'], $atts);
        $src = esc_url(home_url('/' . self::PATH . '/'));
        return '<iframe src="' . $src . '" title="האזור האישי" style="width:100%;border:0;min-height:' . (int) $a['height'] . 'px" loading="lazy"></iframe>';
    }

    /* ------------------------------------------------------------ settings */
    public static function menu() {
        add_options_page('אזור אישי – smscrm', 'אזור אישי – smscrm', 'manage_options', 'insfm-portal', [__CLASS__, 'settings_page']);
    }

    public static function register_settings() {
        register_setting('insfm_portal', self::OPT, ['sanitize_callback' => function ($v) {
            $cur = get_option(self::OPT, []);
            return [
                'agent_key'   => !empty($v['regen']) ? wp_generate_password(48, false, false) : ($cur['agent_key'] ?? ''),
                'agent_phone' => preg_replace('/\D/', '', $v['agent_phone'] ?? ''),
            ];
        }]);
    }

    public static function settings_page() {
        $s = get_option(self::OPT, []);
        $portal = home_url('/' . self::PATH . '/');
        ?>
        <div class="wrap" dir="rtl">
            <h1>אזור אישי – גשר smscrm</h1>
            <form method="post" action="options.php">
                <?php settings_fields('insfm_portal'); ?>
                <table class="form-table">
                    <tr><th>מפתח סוכן (X-Agent-Key)</th>
                        <td><input type="text" readonly class="large-text code" value="<?php echo esc_attr($s['agent_key'] ?? ''); ?>" onclick="this.select()">
                        <p class="description">להעתיק ל-config.json של הסוכן (worker.agent_key).</p>
                        <label><input type="checkbox" name="<?php echo self::OPT; ?>[regen]" value="1"> צור מפתח חדש</label></td></tr>
                    <tr><th>וואטסאפ הסוכן/ת</th>
                        <td><input type="text" name="<?php echo self::OPT; ?>[agent_phone]" value="<?php echo esc_attr($s['agent_phone'] ?? ''); ?>" placeholder="9725XXXXXXXX"></td></tr>
                </table>
                <?php submit_button(); ?>
            </form>
            <p>שורטקוד: <code>[insfm_client_portal]</code> · כתובת ישירה: <a href="<?php echo esc_url($portal); ?>" target="_blank"><?php echo esc_html($portal); ?></a></p>
            <p>בקשות בתור כרגע: <?php echo count((array) get_option(self::QUEUE, [])); ?></p>
        </div>
        <?php
    }
}
INSFM_Client_Portal::init();
