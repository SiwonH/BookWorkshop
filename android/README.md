# BookWorkshop Android 프로토타입 (Chaquopy · 방식 A)

PC판 `app/`(Python 백엔드)과 `app/web/`(HTML/CSS/JS UI)을 **그대로 공유**해서 안드로이드 앱으로 실행하는 Chaquopy 기반 프로토타입입니다.

## 구조
- `android/app/build.gradle.kts`
  - 빌드 시 `syncBookWorkshopPython` 태스크가 `../app/*.py`를 Chaquopy Python 소스로 자동 복사합니다 (`__pycache__`, `client_secret.json` 제외).
  - `syncBookWorkshopWebAssets` 태스크가 `../app/web/**`를 Android `assets/web/`으로 자동 복사합니다.
- `app/android_bridge.py`: Chaquopy에서 호출하는 JSON IPC 브리지 (`init_android_backend`, `dispatch_api`, `flush_android_backend`, `shutdown_android_backend`).
- `app/web/js/bridge.js`: PC(`window.pywebview.api`)와 Android(`window.BookWorkshopAndroid`) 자동 분기 및 Base64 UTF-8 안전 응답 디코딩.
- `MainActivity.kt`: `WebViewAssetLoader`(`https://appassets.androidplatform.net/assets/web/index.html`) + Chrome Custom Tabs OAuth 연동 + 뒤로가기/일시정지 자동 저장(`flush_android_backend`).

## 프로토타입 지원 범위 / 제한
- **포함**: 목차·집필·타자 저널·해시 체인·타임랩스·메모/서랍·테마 20종·Google Drive 백업/동기화·EPUB/TXT/MD 내보내기
- **제외/안내**: `DOCX` 내보내기(`python-docx` 미포함 시 안내 메시지 출력), PC 파일 탐색기 열기, 데스크톱 파일 대화상자

## APK 빌드 방법

### 방법 1. GitHub Actions 클라우드 빌드 (로컬 SDK 설치 불필요)
1. 이 저장소를 GitHub(`SiwonH/BookWorkshop`)에 업로드합니다.
2. GitHub → **Actions** → **Build Android Prototype APK** → **Run workflow**.
3. 완료 후 Artifacts에서 `BookWorkshop-android-debug` (`app-debug.apk`)를 내려받아 폰에 설치합니다.

### 방법 2. 로컬 PC 빌드 (Android Studio 또는 JDK 17 + Android SDK 필요)
- JDK 17, Android SDK (`platform 35`, `build-tools 35.0.0`), Gradle 8.10.2 설치 후:
  ```powershell
  gradle -p android assembleDebug
  ```
- 결과 APK: `android/app/build/outputs/apk/debug/app-debug.apk`
