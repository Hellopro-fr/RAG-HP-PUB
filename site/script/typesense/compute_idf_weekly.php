<?php
/**
 * =============================================================================
 * compute_idf_weekly.php
 * -----------------------------------------------------------------------------
 * Script cron HEBDOMADAIRE : trigger la regeneration du dict IDF Typesense
 * sur le service GKE opti-moteur-front. Le service lance compute_idf.py en
 * background task (FastAPI) et recharge le cache idf_loader en RAM apres.
 *
 * Pattern : meme que sync_synonyms_daily.php (curl HTTP vers service GKE).
 *
 * URL appelee (cron Ecritel) :
 *   https://script.hellopro.fr/script/typesense/compute_idf_weekly.php?token=XXX
 *
 * Endpoint GKE appele :
 *   POST https://api.hellopro.eu/optimoteur-service/admin/compute-idf
 *   Header : X-Admin-Token: <ADMIN_TOKEN>
 *
 * Pourquoi un cron hebdomadaire :
 *   L'IDF (Inverse Document Frequency) varie lentement avec le catalogue.
 *   Le sync quotidien ajoute ~500-2000 produits/jour sur 2M docs = delta
 *   negligeable. Une regeneration hebdo garde le dict frais sans surcout.
 *   A declencher aussi manuellement apres toute ingestion massive de
 *   nouvelles categories (cf migrate_to_gke.sh).
 *
 * Execution en ligne de commande (sans jeton, sans delai web ; conseille
 * pour un lancement a la main, le calcul dure ~20 min) :
 *   php script/typesense/compute_idf_weekly.php   (depuis la racine du site)
 *
 * Comportement :
 *   - Verifie le token GET ?token=XXX (auth cron) ; pas de token en ligne de commande
 *   - POST sur /admin/compute-idf avec X-Admin-Token (auth service)
 *   - Service GKE retourne {"status":"started"} immediatement
 *   - Attend la fin du calcul (1 h max, comme le delai du service), puis
 *     propage le nouvel IDF aux autres pods (/admin/reload-idf)
 *   - Chaque ligne de log est envoyee tout de suite au client
 *
 * Cron suggere : dimanche 4h du matin (apres le sync quotidien synonymes qui
 * tourne a 3h30) :
 *   0 4 * * 0 wget -qO- --tries=1 "https://script.hellopro.fr/script/typesense/compute_idf_weekly.php?token=XXX"
 * (--tries=1 : sans lui, wget relance l'appel s'il est coupe, donc un 2e calcul.)
 * =============================================================================
 */

$EN_CLI = (PHP_SAPI === 'cli');

if (!$EN_CLI) {
    header('Content-Type: text/plain; charset=UTF-8');
}

// Code HTTP de la reponse web (sans effet en ligne de commande, ni une fois
// les premieres lignes de log envoyees).
function code_http($code)
{
    if (PHP_SAPI !== 'cli' && !headers_sent()) {
        http_response_code($code);
    }
}

// =============================================================================
// SECURITE : token jetable (cron PHP)
// =============================================================================
// Jetons lus hors du code : no_read_access/typesense/jetons_typesense.php
// (fichier propre au serveur, jamais copie dans un depot).
$JETONS = @include __DIR__ . '/../../no_read_access/typesense/jetons_typesense.php';
if (!is_array($JETONS) || empty($JETONS['HTTP_COMPUTE_IDF']) || empty($JETONS['ADMIN_TOKEN'])) {
    code_http(500);
    echo "CONFIG - fichier de jetons absent ou incomplet\n";
    exit(1);
}
define('HTTP_TOKEN', $JETONS['HTTP_COMPUTE_IDF']);
define('GKE_ADMIN_TOKEN', $JETONS['ADMIN_TOKEN']);
unset($JETONS);

if (!$EN_CLI && (!isset($_GET['token']) || !is_string($_GET['token']) || !hash_equals(HTTP_TOKEN, $_GET['token']))) {
    code_http(403);
    echo "FORBIDDEN - token manquant ou invalide\n";
    exit;
}

// =============================================================================
// CONFIG
// =============================================================================
// Jeton X-Admin-Token du service GKE (= variable ADMIN_TOKEN du deploiement) :
// GKE_ADMIN_TOKEN, defini plus haut depuis le fichier de jetons.

$IDF_URL = 'https://api.hellopro.eu/optimoteur-service/admin/compute-idf';
$STATUS_URL = 'https://api.hellopro.eu/optimoteur-service/admin/compute-idf/status';
$TIMEOUT_SEC = 30;

$t0 = microtime(true);

// Envoyer chaque ligne de log tout de suite. Avec un tampon de sortie, le
// client web (wget) pouvait ne rien recevoir pendant tout le calcul, couper
// au-dela de son delai de lecture, puis relancer l'appel.
while (ob_get_level() > 0) {
    @ob_end_flush();
}
@ob_implicit_flush(true);

function log_line($level, $msg)
{
    echo '[' . date('Y-m-d\TH:i:s') . "] [$level] $msg\n";
    @flush();
}

log_line('INFO', "POST $IDF_URL");

// =============================================================================
// CHECK STATUT AVANT (eviter double run si une regen est deja en cours)
// =============================================================================
$ch = curl_init($STATUS_URL);
curl_setopt_array($ch, [
    CURLOPT_RETURNTRANSFER => true,
    CURLOPT_TIMEOUT        => $TIMEOUT_SEC,
    CURLOPT_CONNECTTIMEOUT => 10,
    CURLOPT_SSL_VERIFYPEER => false,
    CURLOPT_SSL_VERIFYHOST => false,
]);
$rawStatus = curl_exec($ch);
curl_close($ch);

if ($rawStatus !== false) {
    $statusData = @json_decode($rawStatus, true);
    if (is_array($statusData) && isset($statusData['status']) && $statusData['status'] === 'running') {
        log_line('WARN', "Une regeneration est deja en cours (started_at=" .
                 ($statusData['started_at'] ?? '?') . "). Skip.");
        code_http(409);
        exit(0);
    }
}

// =============================================================================
// TRIGGER /admin/compute-idf
// =============================================================================
$t_declenchement = time();
$ch = curl_init($IDF_URL);
curl_setopt_array($ch, [
    CURLOPT_POST           => true,
    CURLOPT_POSTFIELDS     => '{}',  // body vide, ts_collection prise dans settings
    CURLOPT_HTTPHEADER     => [
        'Content-Type: application/json',
        'X-Admin-Token: ' . GKE_ADMIN_TOKEN,
    ],
    CURLOPT_RETURNTRANSFER => true,
    CURLOPT_TIMEOUT        => $TIMEOUT_SEC,
    CURLOPT_CONNECTTIMEOUT => 10,
    CURLOPT_FAILONERROR    => true,
    CURLOPT_SSL_VERIFYPEER => false,
    CURLOPT_SSL_VERIFYHOST => false,
]);
$raw     = curl_exec($ch);
$errno   = curl_errno($ch);
$errstr  = curl_error($ch);
$http    = curl_getinfo($ch, CURLINFO_HTTP_CODE);
$total_t = curl_getinfo($ch, CURLINFO_TOTAL_TIME);
curl_close($ch);

if ($errno !== 0 || $raw === false) {
    log_line('ERROR', "curl echoue (errno=$errno, http=$http) : $errstr");
    code_http(502);
    exit(1);
}

log_line('INFO', sprintf("trigger OK en %.2fs (http=%d, response=%s)", $total_t, $http, $raw));

// =============================================================================
// PARSE RESPONSE (200 = started, 429 = already running)
// =============================================================================
$data = @json_decode($raw, true);
if (!is_array($data)) {
    log_line('ERROR', "Reponse non-JSON : $raw");
    code_http(502);
    exit(1);
}

$status = $data['status'] ?? 'unknown';
$coll   = $data['collection'] ?? '?';
$dt     = microtime(true) - $t0;

if ($status !== 'started') {
    log_line('WARN', "Statut inattendu : $status (response: $raw)");
    exit(1);
}

log_line('INFO', sprintf("Regen IDF declenchee pour collection=%s en %.2fs", $coll, $dt));

// =============================================================================
// POLLING jusqu'a fin de la regeneration (1 h max)
// =============================================================================
// Chaque pod derriere le LoadBalancer a son propre statut. Un statut demarre
// avant notre declenchement vient d'un autre pod (calcul precedent) : il est
// ignore, sinon son ancien "ok" ou "error" passerait pour celui de ce calcul.
$RELOAD_URL    = 'https://api.hellopro.eu/optimoteur-service/admin/reload-idf';
$POLL_TIMEOUT  = 3600;  // 1 h max (= IDF_TIMEOUT_S cote service)
$POLL_INTERVAL = 15;    // 15s entre les polls
$MARGE_HORLOGE = 120;   // ecart tolere entre les horloges d'Ecritel et de GKE (s)
$elapsed = 0;
$termine = false;

log_line('INFO', "Polling status (max {$POLL_TIMEOUT}s)...");
while ($elapsed < $POLL_TIMEOUT) {
    sleep($POLL_INTERVAL);
    $elapsed += $POLL_INTERVAL;

    $ch = curl_init($STATUS_URL);
    curl_setopt_array($ch, [
        CURLOPT_RETURNTRANSFER => true,
        CURLOPT_TIMEOUT        => 10,
        CURLOPT_SSL_VERIFYPEER => false,
        CURLOPT_SSL_VERIFYHOST => false,
    ]);
    $sRaw = curl_exec($ch);
    curl_close($ch);

    $sData = @json_decode($sRaw, true);
    $sStatus = is_array($sData) ? ($sData['status'] ?? '?') : '?';
    $sDebut  = (is_array($sData) && !empty($sData['started_at'])) ? strtotime($sData['started_at']) : false;
    if ($sDebut === false || $sDebut < $t_declenchement - $MARGE_HORLOGE) {
        $sStatus = 'autre_pod';
    }

    if ($sStatus === 'ok') {
        $duration = $sData['duration_s'] ?? '?';
        $gcs_ok   = $sData['gcs_uploaded'] ?? null;
        log_line('OK', "compute-idf termine apres {$duration}s (gcs_uploaded=" .
                       json_encode($gcs_ok) . ")");
        $termine = true;
        break;
    }
    if ($sStatus === 'error' || $sStatus === 'exception') {
        $stderr_tail = is_array($sData) ? ($sData['stderr_tail'] ?? '') : '';
        log_line('ERROR', "compute-idf en erreur : $stderr_tail");
        exit(1);
    }
    if ($elapsed % 60 === 0) {
        log_line('INFO', "Toujours running apres {$elapsed}s...");
    }
}

if (!$termine) {
    log_line('ERROR', "Timeout polling apres {$POLL_TIMEOUT}s");
    exit(1);
}

// =============================================================================
// PROPAGATION : appeler /admin/reload-idf plusieurs fois pour que les
// differents pods (derriere le LoadBalancer) downloadent le nouvel IDF
// depuis GCS. 5 appels = ~95% de chance que les 2 pods soient touches.
// =============================================================================
log_line('INFO', "Propagation aux autres pods via $RELOAD_URL...");
$pods_reloaded = 0;
for ($i = 1; $i <= 5; $i++) {
    $ch = curl_init($RELOAD_URL);
    curl_setopt_array($ch, [
        CURLOPT_POST           => true,
        CURLOPT_POSTFIELDS     => '',
        CURLOPT_HTTPHEADER     => ['X-Admin-Token: ' . GKE_ADMIN_TOKEN],
        CURLOPT_RETURNTRANSFER => true,
        CURLOPT_TIMEOUT        => 30,
        CURLOPT_SSL_VERIFYPEER => false,
        CURLOPT_SSL_VERIFYHOST => false,
    ]);
    $rRaw = curl_exec($ch);
    $rHttp = curl_getinfo($ch, CURLINFO_HTTP_CODE);
    curl_close($ch);

    $rData = @json_decode($rRaw, true);
    $rStatus = is_array($rData) ? ($rData['status'] ?? '?') : '?';
    log_line('INFO', "  reload #$i : http=$rHttp status=$rStatus");
    if ($rStatus === 'ok') $pods_reloaded++;
    sleep(1);
}

$total = microtime(true) - $t0;
log_line('OK', sprintf("Cron termine en %.2fs (compute + propagation %d/5 pods)",
                       $total, $pods_reloaded));
exit(0);
