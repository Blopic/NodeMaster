# Keep Chaquopy Python runtime classes
-keep class com.chaquo.python.** { *; }

# Keep WebView @JavascriptInterface bridge methods
-keepclassmembers class com.nodemaster.app.MainActivity$AndroidBridge {
    @android.webkit.JavascriptInterface <methods>;
}
-keepattributes *Annotation*
