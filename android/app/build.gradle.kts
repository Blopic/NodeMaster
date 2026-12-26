import java.util.Properties

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("com.chaquo.python")
}

val localProps = Properties().apply {
    val f = rootProject.file("local.properties")
    if (f.exists()) {
        f.inputStream().use { load(it) }
    }
}

val keystoreProps = Properties().apply {
    val f = rootProject.file("keystore.properties")
    if (f.exists()) {
        f.inputStream().use { load(it) }
    }
}

val configuredBuildPython = localProps.getProperty("chaquopy.buildPython")
    ?: System.getenv("CHAQUOPY_BUILD_PYTHON")

val releaseStoreFilePath = System.getenv("NODEMASTER_KEYSTORE_PATH")
    ?: keystoreProps.getProperty("storeFile")
val releaseStorePassword = System.getenv("NODEMASTER_KEYSTORE_PASSWORD")
    ?: keystoreProps.getProperty("storePassword")
val releaseKeyAlias = System.getenv("NODEMASTER_KEY_ALIAS")
    ?: keystoreProps.getProperty("keyAlias")
val releaseKeyPassword = System.getenv("NODEMASTER_KEY_PASSWORD")
    ?: keystoreProps.getProperty("keyPassword")

val hasReleaseSigning = !releaseStoreFilePath.isNullOrBlank() &&
    !releaseStorePassword.isNullOrBlank() &&
    !releaseKeyAlias.isNullOrBlank() &&
    !releaseKeyPassword.isNullOrBlank() &&
    rootProject.file(releaseStoreFilePath).exists()

val allowUnsignedRelease = (project.findProperty("allowUnsigned")?.toString()?.equals("true", ignoreCase = true) == true) ||
    System.getenv("NODEMASTER_ALLOW_UNSIGNED")?.equals("true", ignoreCase = true) == true

val generatedPythonRoot = layout.buildDirectory.dir("generated/nodemaster-python")

val syncNodeMasterPython by tasks.registering(Sync::class) {
    from(rootProject.file("../nodemaster")) {
        exclude("**/__pycache__/**", "**/*.pyc", "**/*.pyo")
    }
    into(generatedPythonRoot.map { it.dir("nodemaster") })
}

android {
    namespace = "com.nodemaster.app"
    compileSdk = 35
    buildToolsVersion = "35.0.0"

    defaultConfig {
        applicationId = "com.nodemaster.app"
        minSdk = 24
        targetSdk = 35
        versionCode = 6
        versionName = "0.4.0"

        ndk {
            abiFilters += listOf("arm64-v8a")
        }
    }

    signingConfigs {
        if (hasReleaseSigning) {
            create("release") {
                storeFile = rootProject.file(releaseStoreFilePath!!)
                storePassword = releaseStorePassword
                keyAlias = releaseKeyAlias
                keyPassword = releaseKeyPassword
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            if (hasReleaseSigning) {
                signingConfig = signingConfigs.getByName("release")
            }
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }

    packaging {
        jniLibs {
            useLegacyPackaging = false
        }
    }
}

chaquopy {
    defaultConfig {
        version = "3.13"
        if (!configuredBuildPython.isNullOrBlank()) {
            buildPython(configuredBuildPython)
        }
        extractPackages("nodemaster")
        pip {
            install("-r", rootProject.file("requirements-android.txt").absolutePath)
        }
    }
    sourceSets {
        getByName("main") {
            srcDir(generatedPythonRoot.get().asFile)
        }
    }
}

tasks.matching {
    (it.name.startsWith("merge") && it.name.endsWith("PythonSources")) ||
        it.name == "preBuild"
}.configureEach {
    dependsOn(syncNodeMasterPython)
}

tasks.matching {
    it.name.contains("Release") &&
        (it.name.startsWith("assemble") || it.name.startsWith("bundle") || it.name.startsWith("package"))
}.configureEach {
    doFirst {
        if (!hasReleaseSigning && !allowUnsignedRelease) {
            throw GradleException(
                "Release signing is not configured (set android/keystore.properties or NODEMASTER_KEYSTORE_* env vars). " +
                    "Pass -PallowUnsigned=true to explicitly allow an unsigned Release build."
            )
        }
    }
}

dependencies {
    testImplementation("junit:junit:4.13.2")
    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("androidx.activity:activity-ktx:1.9.3")
}
