<?php
/**
 * Plugin Name: INSFM Portal Demo
 * Description: דמו של האזור האישי (נתוני דוגמה בלבד) בכתובת /portal-demo/
 * Version: 0.1.0
 * Author: Avi
 */
if (!defined('ABSPATH')) exit;
add_action('init', function () {
    $path = trim(parse_url($_SERVER['REQUEST_URI'] ?? '', PHP_URL_PATH), '/');
    if ($path !== 'portal-demo') return;
    nocache_headers();
    header('X-Robots-Tag: noindex, nofollow');
    header('Content-Type: text/html; charset=utf-8');
    status_header(200);
    readfile(__DIR__ . '/portal.html');
    exit;
}, 0);
