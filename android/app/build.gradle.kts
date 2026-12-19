import java.util.Properties
import java.security.MessageDigest
import groovy.json.JsonSlurper

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.plugin.compose")
    id("com.chaquo.python")
}

// 一键打包用独立目录，避免复用上次的 APK 和引擎。
val releaseDir = providers.gradleProperty("ldReleaseDir").orNull?.let { file(it) }
releaseDir?.let { layout.buildDirectory.set(it.resolve("apk")) }

android {
    namespace = "com.videodl.app"
    compileSdk = 37
    ndkVersion = "28.2.13676358"

    defaultConfig {
        applicationId = "com.videodl.app"
        minSdk = 29                 // Android 10+：可以免权限写入「下载」文件夹
        targetSdk = 36
        versionCode = 24
        versionName = "2.9.2"
        ndk {
            abiFilters += listOf("arm64-v8a")     // 手机基本都是 arm64，只打这一种，安装包小一半
        }
    }

    // 正式签名：密钥放在项目外层的「签名密钥」文件夹（不在 android 工程里，免得打包源码时带出去）。
    // 以后所有版本都必须用同一个密钥签名，朋友手机上才能直接覆盖升级。
    val keyProps = rootProject.file("../签名密钥/keystore.properties")
    signingConfigs {
        if (keyProps.exists()) {
            create("release") {
                val p = Properties().apply { keyProps.inputStream().use { load(it) } }
                storeFile = File(keyProps.parentFile, p.getProperty("storeFile"))
                storePassword = p.getProperty("storePassword")
                keyAlias = p.getProperty("keyAlias")
                keyPassword = p.getProperty("keyPassword")
                // minSdk >= 24 时 Gradle 默认只签 v2，2.7.1 起 v1 也签上。手机说「缺少开发者证书」「没有签名文件」
                // 和签名方式没有关系，是安装包下坏了（改坏一个字节就会报），所以更新改成在软件里下载并核对（AppUpdate.kt）
                enableV1Signing = true
                enableV2Signing = true
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false      // Python 端按名字回调 Kotlin 方法，混淆会改名导致下载失败
            signingConfig = signingConfigs.findByName("release")
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    buildFeatures {
        compose = true
    }
    // 单元测试（src/test）在电脑的 Java 里跑：安卓自己的接口都是空壳，调了返回 null / 0，不报错
    testOptions {
        unitTests.isReturnDefaultValues = true
    }
    // 把界面存进 object 会一直占着内存，当成错误。确实只放 applicationContext 的，在那里标 @SuppressLint 写清楚
    lint {
        error += "StaticFieldLeak"
    }
    // 网盘引擎是一个可执行文件（libpanengine.so）：安装时要解压到 nativeLibraryDir 才能运行
    packaging {
        jniLibs {
            useLegacyPackaging = true
        }
    }
    sourceSets {
        getByName("main").assets.srcDir(layout.buildDirectory.dir("noticeAssets").get().asFile)
        releaseDir?.let { getByName("release").assets.srcDir(it.resolve("assets")) }
        getByName("main") {
            jniLibs.srcDir(layout.buildDirectory.dir("panlib").get().asFile)
        }
    }
}

// 没有签名时不能让 assembleRelease 退回到生成 unsigned.apk。普通调试和离线检查不用密钥。
gradle.taskGraph.whenReady {
    if (hasTask(":app:preReleaseBuild")) {
        val key = android.signingConfigs.findByName("release")
        check(key?.storeFile?.isFile == true) { "缺少安卓正式签名密钥，请检查签名密钥/keystore.properties 和密钥文件" }
    }
}

// 网盘下载引擎（Go，源码在项目根目录的 pan/，和电脑版同一份）：用 NDK 编译成安卓可执行文件。
// 文件名必须是 lib*.so，安装时才会放进 App 可以执行的目录。需要 Go 1.26+ 和 Android NDK。
val buildPanEngine = tasks.register<Exec>("buildPanEngine") {
    val panDir = rootProject.file("../pan")
    val out = layout.buildDirectory.file("panlib/arm64-v8a/libpanengine.so")
    inputs.dir(panDir.resolve("internal"))
    inputs.dir(panDir.resolve("cmd/pan-engine"))
    inputs.file(panDir.resolve("go.mod"))
    inputs.file(panDir.resolve("go.sum"))
    // 真正下载时每个任务都单独核验分块。让兜底存储也和电脑版一样用 Bolt，保留旧 .torrent.db。
    val goTags = "nowebtorrent,purego_utp,nosqlite"
    inputs.property("goTags", goTags)
    outputs.file(out)
    val sdkDir = Properties().apply {
        rootProject.file("local.properties").takeIf { it.exists() }?.inputStream()?.use { load(it) }
    }.getProperty("sdk.dir") ?: System.getenv("ANDROID_HOME") ?: "${System.getenv("LOCALAPPDATA")}/Android/Sdk"
    val ndkVersion = android.ndkVersion
    val ndk = File(sdkDir, "ndk/$ndkVersion")
    inputs.property("ndkVersion", ndkVersion)
    val windows = System.getProperty("os.name").lowercase().contains("windows")
    val host = if (windows) "windows-x86_64" else if (System.getProperty("os.name").lowercase().contains("mac")) "darwin-x86_64" else "linux-x86_64"
    val clang = File(ndk, "toolchains/llvm/prebuilt/$host/bin/aarch64-linux-android29-clang" + if (windows) ".cmd" else "")
    workingDir = panDir
    environment("GOOS", "android")
    environment("GOARCH", "arm64")
    environment("CGO_ENABLED", "1")          // 用 Android 自己的 DNS 解析（纯 Go 在安卓上找不到 DNS 服务器）
    environment("CC", clang.absolutePath)
    commandLine("go", "build", "-tags", goTags, "-trimpath", "-ldflags", "-s -w", "-o", out.get().asFile.absolutePath, "./cmd/pan-engine")
}
tasks.named("preBuild") { dependsOn(buildPanEngine) }

// 只带本端的文本。按实际打包的运行时依赖核对，测试工具不进清单。
val noticeDir = rootProject.file("../notices")
val copyNotices = tasks.register<Sync>("copyNotices") {
    from(noticeDir) { include("common.txt", "android.txt") }
    into(layout.buildDirectory.dir("noticeAssets/notices"))
    inputs.file(noticeDir.resolve("manifest.json"))
    doFirst {
        val manifest = JsonSlurper().parse(noticeDir.resolve("manifest.json")) as Map<*, *>
        val hashes = manifest["sha256"] as Map<*, *>
        for (name in listOf("common", "android")) {
            val raw = noticeDir.resolve("$name.txt").readText().replace("\r\n", "\n")
            val hash = MessageDigest.getInstance("SHA-256").digest(raw.toByteArray())
            check(hash.joinToString("") { "%02x".format(it) } == hashes[name]) { "随包许可文本有变化，请核对 $name" }
        }
    }
}
tasks.named("preBuild") { dependsOn(copyNotices) }
listOf("debug", "release").forEach { variant ->
    val classpath = providers.provider { configurations.getByName(variant + "RuntimeClasspath") }
    tasks.matching { it.name == "merge" + variant.replaceFirstChar { c -> c.uppercase() } + "Assets" }.configureEach {
        dependsOn(copyNotices)
        val modules = classpath.map { cp ->
            cp.resolvedConfiguration.resolvedArtifacts.map { it.moduleVersion.id.toString() }.distinct().sorted()
        }
        inputs.property("noticeModules", modules)
        inputs.file(noticeDir.resolve("manifest.json"))
        doFirst {
            val data = JsonSlurper().parse(noticeDir.resolve("manifest.json")) as Map<*, *>
            val locked = (data["android"] as Map<*, *>)["runtime"]
            check(locked == modules.get()) { "安卓随包依赖已有增减，请复核 notices 清单" }
        }
    }
}

// 内置的解析内核版本：和电脑版一致；yt-dlp-ejs（YouTube 验证脚本）必须和 yt-dlp 配套，升级时两个一起改
val ytDlpVersion = "2026.12.12"
val ytDlpEjsVersion = "0.9.0"

// 解析核心直接复用电脑版源码：构建前把需要的文件同步进来（电脑版改了，手机版重新编译就会带上）
val syncPythonCore = tasks.register<Sync>("syncPythonCore") {
    from(rootProject.file("../app")) {
        include("__init__.py", "core/*.py", "extractors.py", "collection.py", "bilibili.py", "danmaku.py", "config.py", "fsutil.py", "explain.py", "login_check.py",
            "history.py", "details.py", "task_files.py", "fastdl.py", "fastfd.py", "ffprog.py", "fragfix.py", "clip.py", "bili_lists.py", "core_update.py", "app_update.py", "gdrive.py", "cloud_guide.py", "secure_store.py", "runtime_update.py",
            "page_sniff.py", "sniffer.py", "browser.py", "motion_photo.py", "comments.py", "comment_page.py", "help_guide.py",
            "fonts/VDSans-Regular.ttf", "fonts/VDSans-SemiBold.ttf", "fonts/VDSerif-Regular.ttf", "fonts/VDSerif-SemiBold.ttf",
            "fonts/OFL.txt")       // 评论存档网页里嵌的英文字体（SIL OFL）
    }
    into(layout.buildDirectory.dir("pycore/app"))
    // 内置内核的版本号：App 里在线更新内核时，只有比它新才会使用下载的版本
    inputs.property("ytDlpVersion", ytDlpVersion)
    inputs.property("ytDlpEjsVersion", ytDlpEjsVersion)
    doLast {
        layout.buildDirectory.file("pycore/app/_bundled.py").get().asFile.writeText(
            "# 构建时生成，不要手改\nYTDLP = '$ytDlpVersion'\nYTDLP_EJS = '$ytDlpEjsVersion'\n")
    }
}
tasks.named("preBuild") { dependsOn(syncPythonCore) }
tasks.matching { it.name.endsWith("PythonSources") }.configureEach { dependsOn(syncPythonCore) }

// 构建时用的 Python 3.13（只在打包时用来装 pip 依赖）：按顺序找
//   local.properties 里的 chaquopy.buildPython=… → 环境变量 CHAQUOPY_BUILD_PYTHON → 都没有就让 Chaquopy 自己找（py -3.13 / python3.13）
// 换电脑构建不用改这个文件（local.properties 不进 Git）
val buildPythonPath: String? = run {
    val local = rootProject.file("local.properties")
    val fromLocal = if (local.exists()) Properties().apply { local.inputStream().use { load(it) } }.getProperty("chaquopy.buildPython") else null
    (fromLocal ?: System.getenv("CHAQUOPY_BUILD_PYTHON"))?.trim()?.takeIf { it.isNotEmpty() }
}

chaquopy {
    defaultConfig {
        version = "3.13"
        buildPythonPath?.let { buildPython(it) }
        pip {
            install("yt-dlp==$ytDlpVersion")
            install("yt-dlp-ejs==$ytDlpEjsVersion")
            install("requests==2.34.2")
            install("segno==1.6.6")
        }
    }
    sourceSets {
        getByName("main") {
            srcDir("src/main/python")
            srcDir(layout.buildDirectory.dir("pycore").get().asFile)
        }
    }
}

// 单元测试跑完说一声跑了几个（和 Python 的测试写法一样，tools/release_check.py 认得）
tasks.withType<Test>().configureEach {
    testLogging.exceptionFormat = org.gradle.api.tasks.testing.logging.TestExceptionFormat.FULL      // 没过的说清楚是哪一行、差在哪
    addTestListener(object : TestListener {
        override fun beforeSuite(suite: TestDescriptor) = Unit
        override fun beforeTest(test: TestDescriptor) = Unit
        override fun afterTest(test: TestDescriptor, result: TestResult) = Unit
        override fun afterSuite(suite: TestDescriptor, result: TestResult) {
            if (suite.parent != null) return
            val bad = result.failedTestCount
            println("Ran ${result.testCount} tests in testDebugUnitTest\n" + if (bad > 0) "FAILED (failures=$bad)" else "OK")
        }
    })
}

dependencies {
    val composeBom = platform("androidx.compose:compose-bom:2026.09.00")
    implementation(composeBom)
    implementation("androidx.compose.material3:material3")
    implementation("androidx.compose.ui:ui")
    implementation("androidx.compose.ui:ui-tooling-preview")
    implementation("androidx.compose.material:material-icons-core")
    implementation("androidx.activity:activity-compose:1.13.0")
    implementation("androidx.lifecycle:lifecycle-viewmodel-compose:2.11.0")
    implementation("androidx.core:core-ktx:1.19.1")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.11.0")
    implementation("io.coil-kt.coil3:coil-compose:3.6.3")
    implementation("io.coil-kt.coil3:coil-network-okhttp:3.6.3")
    // 扫网盘分享二维码：ZXing 解码（纯 Java，不依赖谷歌服务）；相机用系统的 Camera2（CameraX 会让安装包大 6 MB）
    implementation("com.google.zxing:core:3.5.4")
    // 弹幕版：用手机硬件编码器把弹幕画进视频（谷歌官方 Media3）
    val media3 = "1.11.1"
    implementation("androidx.media3:media3-transformer:$media3")
    implementation("androidx.media3:media3-effect:$media3")
    implementation("androidx.media3:media3-common:$media3")
    // 后台打开网页找视频（PageFetcher.watch）：让网页组件静音、在播放器的框架里也能自动播放
    implementation("androidx.webkit:webkit:1.14.0")
    // YouTube 的 JS 验证：借用系统 WebView 的 V8 引擎（手机上没有 Node.js）
    implementation("androidx.javascriptengine:javascriptengine:1.1.1")
    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20240303")
}
