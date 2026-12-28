plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("com.chaquo.python")
}

val syncBookWorkshopPython by tasks.registering(Sync::class) {
    description = "Sync shared Python backend from ../app into Chaquopy python source root"
    from(rootProject.file("../app")) {
        include("*.py")
        exclude("**/__pycache__/**", "**/*.pyc", "**/*.pyo", "**/client_secret.json")
    }
    into(layout.projectDirectory.dir("src/main/python/app"))
}

val syncBookWorkshopWebAssets by tasks.registering(Sync::class) {
    description = "Sync shared HTML/CSS/JS UI from ../app/web into Android assets"
    from(rootProject.file("../app/web")) {
        exclude("**/.DS_Store")
    }
    into(layout.projectDirectory.dir("src/main/assets/web"))
}

val prepareAndroidOAuthAsset by tasks.registering {
    description = "Optionally inject Google OAuth client JSON into generated build assets during CI builds"
    val outDirProvider = layout.buildDirectory.dir("generated/oauthAssets")
    outputs.dir(outDirProvider)
    val secretPathProp = providers.gradleProperty("clientSecretFile").orNull
    doLast {
        val outDir = outDirProvider.get().asFile
        if (outDir.exists()) {
            outDir.deleteRecursively()
        }
        outDir.mkdirs()
        if (!secretPathProp.isNullOrBlank()) {
            val src = file(secretPathProp)
            if (src.isFile) {
                src.copyTo(outDir.resolve("oauth_client_secret.json"), overwrite = true)
            }
        }
    }
}

val sharedAppVersion: String = run {
    val initFile = rootProject.file("../app/__init__.py")
    if (initFile.isFile) {
        val m = Regex("""APP_VERSION\s*=\s*["']([^"']+)["']""").find(initFile.readText(Charsets.UTF_8))
        m?.groupValues?.get(1)?.trim() ?: "1.0.3"
    } else {
        "1.0.3"
    }
}
val androidBuildVersionCode = 11

android {
    namespace = "com.bookworkshop.android"
    compileSdk = 35

    buildFeatures {
        buildConfig = true
    }

    defaultConfig {
        applicationId = "com.bookworkshop.android"
        minSdk = 24
        targetSdk = 35
        versionCode = androidBuildVersionCode
        versionName = sharedAppVersion

        buildConfigField("String", "BUNDLED_APP_VERSION", "\"$sharedAppVersion\"")
        buildConfigField("int", "ANDROID_VERSION_CODE", "$androidBuildVersionCode")

        ndk {
            abiFilters += listOf("arm64-v8a", "x86_64")
        }
    }

    signingConfigs {
        getByName("debug") {
            val ksProp = providers.gradleProperty("debugKeystoreFile").orNull
            if (!ksProp.isNullOrBlank()) {
                val ksFile = file(ksProp)
                if (ksFile.isFile) {
                    storeFile = ksFile
                    storePassword = "android"
                    keyAlias = "androiddebugkey"
                    keyPassword = "android"
                }
            }
        }
    }

    buildTypes {
        debug {
            isMinifyEnabled = false
            signingConfig = signingConfigs.getByName("debug")
        }
        release {
            isMinifyEnabled = false
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro",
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

    sourceSets {
        getByName("main") {
            assets.srcDirs("src/main/assets", layout.buildDirectory.dir("generated/oauthAssets"))
        }
    }
}

chaquopy {
    defaultConfig {
        version = "3.10"
        val buildPyProp = providers.gradleProperty("chaquopyBuildPython").orNull
        if (!buildPyProp.isNullOrBlank()) {
            buildPython(buildPyProp)
        }
        // Pure stdlib prototype: no external pip wheels required.
        // Optional future packages (e.g., python-docx) can be added here.
    }
}

tasks.named("preBuild") {
    dependsOn(syncBookWorkshopPython, syncBookWorkshopWebAssets, prepareAndroidOAuthAsset)
}

tasks.matching { it.name.startsWith("merge") && it.name.endsWith("PythonSources") }.configureEach {
    dependsOn(syncBookWorkshopPython)
}

tasks.matching { (it.name.startsWith("merge") || it.name.startsWith("generate")) && it.name.endsWith("Assets") }.configureEach {
    dependsOn(syncBookWorkshopWebAssets, prepareAndroidOAuthAsset)
}

dependencies {
    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("androidx.webkit:webkit:1.12.1")
    implementation("androidx.browser:browser:1.8.0")
}
