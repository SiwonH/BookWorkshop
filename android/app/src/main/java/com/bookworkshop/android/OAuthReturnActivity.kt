package com.bookworkshop.android

import android.app.Activity
import android.content.Intent
import android.os.Bundle

/**
 * Translucent deep-link trampoline matching Google AppAuth's RedirectUriReceiverActivity pattern.
 * Extends plain Activity (not AppCompatActivity) so @android:style/Theme.Translucent.NoTitleBar works safely.
 */
class OAuthReturnActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val returnIntent = Intent(this, MainActivity::class.java).apply {
            action = MainActivity.ACTION_OAUTH_RETURN
            data = intent?.data
            addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP)
        }
        startActivity(returnIntent)
        finish()
    }
}
