package com.example.help_stu_agent;

import android.app.Activity;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;

/** The provider owner sends the real persistable grant to the target APK through an Activity intent. */
public class ImportGrantFixtureActivity extends Activity {
    @Override public void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        Uri uri = Uri.parse("content://com.example.help_stu_agent.test.imports/" + getIntent().getStringExtra("document"));
        startActivity(new Intent().setClassName("com.example.help_stu_agent", "com.example.help_stu_agent.MainActivity")
            .setData(uri).addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION));
        finish();
    }
}
