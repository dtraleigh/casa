<?php
/**
 * Plugin Name:       casa Tagger
 * Description:       Locked-down role and REST API rules for the account that casa's DTRaleigh tag tool uses.
 * Version:           1.0.0
 * Requires at least: 5.7
 * Requires PHP:      7.0
 * License:           GPL-2.0-or-later
 *
 * INSTALL
 *   Copy this file to wp-content/mu-plugins/ (create the folder if it doesn't
 *   exist). Must-use plugins load automatically; there is nothing to activate.
 *
 * WHAT IT DOES
 *   Everything below applies only to users with the casa_tagger role. Every
 *   other account is unaffected.
 *
 *   1. Role. Creates "casa Tagger" with only the capabilities listed in
 *      casa_tagger_caps().
 *   2. API only. Password sign-ins (wp-login.php, XML-RPC) are refused. The
 *      account works only through the REST API with an application password.
 *   3. REST allowlist. Reads under /wp/v2/ are allowed, and WordPress's usual
 *      capability checks still apply to them. The only writes allowed are:
 *        - setting a post's tags and categories (no other field of the post);
 *        - creating, renaming and deleting tags and categories.
 *      Any other request gets a 403 error with the code casa_tagger_forbidden.
 *   4. Content safety. When a request changes only a post's tags, WordPress
 *      still saves the post's whole content again. For users without the
 *      unfiltered_html capability, it runs that content through kses on save,
 *      which can strip iframes, embeds, scripts and some inline styles. Rule 3
 *      means these requests can't carry content, so the plugin turns kses off
 *      for them, as it already is for administrators, and the content is saved
 *      as it was.
 *   5. Optional IP lock. See "IP LOCK" below.
 *   6. Status. GET /wp-json/casa-tagger/v1/status reports the plugin version,
 *      the role's capabilities and the IP lock, for casa's dtr_wp_check command.
 *
 * CHANGING PERMISSIONS
 *   Edit casa_tagger_caps() or casa_tagger_write_rules(), then bump the Version
 *   above and CASA_TAGGER_VERSION below. The role is rebuilt once, on the first
 *   request after the version changes.
 *
 * IP LOCK (optional)
 *   Add this to wp-config.php, above "That's all, stop editing!":
 *
 *       define( 'CASA_TAGGER_ALLOWED_IPS', '203.0.113.7' );  // comma-separate several
 *
 *   Application-password sign-ins for this role from any other address are then
 *   refused. Before turning it on, look at the "Last IP" column in the user's
 *   Application Passwords table: it must show emo-server's public address. If it
 *   shows a proxy or CDN address instead, the lock would refuse every request.
 *
 * REMOVING
 *   Revoke the application password, delete the user, then delete this file.
 *   The role stays in the database with no users; `wp role delete casa_tagger`
 *   removes it.
 */

defined( 'ABSPATH' ) || exit;

// If the file is loaded twice (say, also copied into plugins/), keep the first copy.
if ( defined( 'CASA_TAGGER_VERSION' ) ) {
	return;
}

define( 'CASA_TAGGER_VERSION', '1.0.0' );
define( 'CASA_TAGGER_ROLE', 'casa_tagger' );
define( 'CASA_TAGGER_ROLE_NAME', 'casa Tagger' );
define( 'CASA_TAGGER_VERSION_OPTION', 'casa_tagger_version' );

/**
 * The role's capabilities, and nothing else: it cannot publish or delete posts,
 * upload media, manage users, or change plugins, themes or settings.
 *
 * @return string[]
 */
function casa_tagger_caps() {
	return array(
		'read',                  // Basic access.
		'edit_posts',            // Assign tags and categories; read drafts through the API.
		'edit_others_posts',     // The posts belong to another account.
		'edit_published_posts',  // Most posts are published.
		'edit_private_posts',
		'read_private_posts',
		'manage_categories',     // Create, rename and delete tags and categories.
	);
}

/**
 * The only REST writes the role may make. Each rule lists the request fields it
 * accepts; a request that sends any other field is refused.
 *
 * kses_off: the request re-saves the post's existing content, so kses is
 * turned off to keep that content unchanged (see rule 4 in the header).
 *
 * @return array[]
 */
function casa_tagger_write_rules() {
	$edit = array( 'POST', 'PUT', 'PATCH' );

	return array(
		// Set a post's tags and categories.
		array(
			'route'    => '#^/wp/v2/posts/\d+$#i',
			'methods'  => $edit,
			'params'   => array( 'tags', 'categories' ),
			'kses_off' => true,
		),
		// Create a tag or category (also how undo restores a deleted one).
		array(
			'route'   => '#^/wp/v2/(?:tags|categories)$#i',
			'methods' => array( 'POST' ),
			'params'  => array( 'name', 'slug', 'description', 'parent' ),
		),
		// Rename a tag or category.
		array(
			'route'   => '#^/wp/v2/(?:tags|categories)/\d+$#i',
			'methods' => $edit,
			'params'  => array( 'name', 'slug', 'description', 'parent' ),
		),
		// Delete a tag or category. Terms have no trash, so WordPress requires force=true.
		array(
			'route'   => '#^/wp/v2/(?:tags|categories)/\d+$#i',
			'methods' => array( 'DELETE' ),
			'params'  => array( 'force' ),
		),
	);
}

/**
 * Fields any allowed request may also send. They change only the shape of the
 * response, not what is saved.
 *
 * @return string[]
 */
function casa_tagger_harmless_params() {
	return array( 'context', '_fields', 'rest_route' );
}

/**
 * @param mixed $user
 * @return bool
 */
function casa_tagger_is_tagger( $user ) {
	return $user instanceof WP_User
		&& $user->exists()
		&& in_array( CASA_TAGGER_ROLE, (array) $user->roles, true );
}

/* -------------------------------------------------------------------------
 * 1. Role
 * ---------------------------------------------------------------------- */

/**
 * Creates the role, or brings it in line with casa_tagger_caps(), once per
 * plugin version.
 */
function casa_tagger_sync_role() {
	if ( get_option( CASA_TAGGER_VERSION_OPTION ) === CASA_TAGGER_VERSION ) {
		return;
	}

	$wanted = array_fill_keys( casa_tagger_caps(), true );
	$role   = get_role( CASA_TAGGER_ROLE );

	if ( null === $role ) {
		add_role( CASA_TAGGER_ROLE, CASA_TAGGER_ROLE_NAME, $wanted );
	} else {
		// Update in place rather than delete and re-add, so the role never
		// disappears for a concurrent request.
		foreach ( array_keys( $role->capabilities ) as $cap ) {
			if ( ! isset( $wanted[ $cap ] ) ) {
				$role->remove_cap( $cap );
			}
		}
		foreach ( array_keys( $wanted ) as $cap ) {
			$role->add_cap( $cap );
		}
	}

	update_option( CASA_TAGGER_VERSION_OPTION, CASA_TAGGER_VERSION );
}
add_action( 'init', 'casa_tagger_sync_role' );

/* -------------------------------------------------------------------------
 * 2. API only
 * ---------------------------------------------------------------------- */

/**
 * Refuses password sign-ins: wp-login.php, XML-RPC, and anything else that goes
 * through wp_authenticate(). This runs before WordPress checks the password, so
 * guessing the password gets nowhere. Application passwords are checked by a
 * different function and are not affected.
 *
 * @param WP_User|WP_Error $user
 * @return WP_User|WP_Error
 */
function casa_tagger_refuse_password_login( $user ) {
	if ( casa_tagger_is_tagger( $user ) ) {
		return new WP_Error(
			'casa_tagger_api_only',
			'<strong>Error:</strong> This account is used by casa through the REST API and cannot sign in.'
		);
	}
	return $user;
}
add_filter( 'wp_authenticate_user', 'casa_tagger_refuse_password_login', 1 );

/**
 * Runs after an application password has been accepted, and can still refuse
 * it: no XML-RPC, and the optional IP lock.
 *
 * @param WP_Error $error
 * @param WP_User  $user
 */
function casa_tagger_check_application_password( $error, $user ) {
	if ( ! casa_tagger_is_tagger( $user ) ) {
		return;
	}

	if ( defined( 'XMLRPC_REQUEST' ) && XMLRPC_REQUEST ) {
		$error->add( 'casa_tagger_no_xmlrpc', 'This account cannot use XML-RPC.' );
	}

	$allowed = casa_tagger_allowed_ips();
	$ip      = isset( $_SERVER['REMOTE_ADDR'] ) ? (string) $_SERVER['REMOTE_ADDR'] : '';
	if ( $allowed && ! casa_tagger_ip_in( $ip, $allowed ) ) {
		$error->add( 'casa_tagger_ip_not_allowed', 'This account cannot sign in from this IP address.' );
	}
}
add_action( 'wp_authenticate_application_password_errors', 'casa_tagger_check_application_password', 10, 2 );

/* -------------------------------------------------------------------------
 * 3 and 4. REST allowlist and content safety
 * ---------------------------------------------------------------------- */

/**
 * Limits what a casa_tagger user can do through the REST API. Runs after
 * WordPress has matched the route and before the endpoint's own permission
 * check, which still applies to everything allowed here. Anything that matches
 * no rule is refused.
 *
 * @param mixed           $response Null, or an error from an earlier check.
 * @param array           $handler
 * @param WP_REST_Request $request
 * @return mixed
 */
function casa_tagger_rest_guard( $response, $handler, $request ) {
	if ( is_wp_error( $response ) || ! casa_tagger_is_tagger( wp_get_current_user() ) ) {
		return $response;
	}

	$method = $request->get_method();
	$route  = $request->get_route();

	if ( 'GET' === $method || 'HEAD' === $method ) {
		if ( '/' === $route || preg_match( '#^/(?:wp/v2|casa-tagger/v1)(?:/|$)#i', $route ) ) {
			return $response;
		}
		return casa_tagger_forbidden( sprintf( 'casa_tagger cannot read %s.', $route ) );
	}

	foreach ( casa_tagger_write_rules() as $rule ) {
		if ( ! in_array( $method, $rule['methods'], true ) || ! preg_match( $rule['route'], $route ) ) {
			continue;
		}

		$extra = array_diff( casa_tagger_sent_params( $request ), $rule['params'], casa_tagger_harmless_params() );
		if ( $extra ) {
			return casa_tagger_forbidden(
				sprintf( 'casa_tagger cannot send %s to %s %s.', implode( ', ', $extra ), $method, $route )
			);
		}

		if ( ! empty( $rule['kses_off'] ) ) {
			kses_remove_filters();
		}
		return $response;
	}

	return casa_tagger_forbidden( sprintf( 'casa_tagger cannot %s %s.', $method, $route ) );
}
add_filter( 'rest_request_before_callbacks', 'casa_tagger_rest_guard', 999, 3 );

/**
 * The names of every field the client sent, from the query string, a form
 * body, a JSON body or an upload.
 *
 * @param WP_REST_Request $request
 * @return string[]
 */
function casa_tagger_sent_params( $request ) {
	// Reading the params makes WordPress parse JSON and form bodies first.
	$request->get_params();

	$keys    = array();
	$sources = array(
		$request->get_query_params(),
		$request->get_body_params(),
		$request->get_json_params(),
		$request->get_file_params(),
	);
	foreach ( $sources as $source ) {
		// A JSON body that isn't an object becomes key "0", which no rule allows.
		$keys = array_merge( $keys, array_keys( (array) $source ) );
	}

	return array_values( array_unique( array_map( 'strval', $keys ) ) );
}

/**
 * @param string $message
 * @return WP_Error
 */
function casa_tagger_forbidden( $message ) {
	return new WP_Error( 'casa_tagger_forbidden', $message, array( 'status' => 403 ) );
}

/* -------------------------------------------------------------------------
 * 5. IP lock
 * ---------------------------------------------------------------------- */

/**
 * The addresses in CASA_TAGGER_ALLOWED_IPS, or an empty array when the lock is off.
 *
 * @return string[]
 */
function casa_tagger_allowed_ips() {
	if ( ! defined( 'CASA_TAGGER_ALLOWED_IPS' ) ) {
		return array();
	}

	$ips = CASA_TAGGER_ALLOWED_IPS;
	if ( is_string( $ips ) ) {
		$ips = explode( ',', $ips );
	}

	return array_values( array_filter( array_map( 'trim', (array) $ips ) ) );
}

/**
 * Compares addresses in binary form, so differently written IPv6 addresses
 * still match. An invalid entry matches nothing, which keeps the lock closed.
 *
 * @param string   $ip
 * @param string[] $allowed
 * @return bool
 */
function casa_tagger_ip_in( $ip, $allowed ) {
	if ( ! filter_var( $ip, FILTER_VALIDATE_IP ) ) {
		return false;
	}

	$packed = inet_pton( $ip );
	foreach ( $allowed as $candidate ) {
		if ( filter_var( $candidate, FILTER_VALIDATE_IP ) && inet_pton( $candidate ) === $packed ) {
			return true;
		}
	}
	return false;
}

/* -------------------------------------------------------------------------
 * 6. Status endpoint
 * ---------------------------------------------------------------------- */

function casa_tagger_register_routes() {
	register_rest_route(
		'casa-tagger/v1',
		'/status',
		array(
			'methods'             => 'GET',
			'callback'            => 'casa_tagger_rest_status',
			'permission_callback' => 'casa_tagger_can_view_status',
		)
	);
}
add_action( 'rest_api_init', 'casa_tagger_register_routes' );

/**
 * @return bool
 */
function casa_tagger_can_view_status() {
	return casa_tagger_is_tagger( wp_get_current_user() ) || current_user_can( 'manage_options' );
}

/**
 * @return array
 */
function casa_tagger_rest_status() {
	$role = get_role( CASA_TAGGER_ROLE );
	$caps = $role ? array_keys( array_filter( $role->capabilities ) ) : array();
	sort( $caps );

	return array(
		'plugin_version'    => CASA_TAGGER_VERSION,
		'role'              => CASA_TAGGER_ROLE,
		'role_synced_for'   => get_option( CASA_TAGGER_VERSION_OPTION ),
		'role_capabilities' => $caps,
		'allowed_ips'       => casa_tagger_allowed_ips(),
	);
}
