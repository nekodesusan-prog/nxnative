// dm/ios/Sources/PrewarmUpload.swift for the Windows build (no Swift toolchain): the automatic prewarm-list upload is not ported, so the schedule front_ios.m calls does nothing.
// The upload only runs when the app's Info.plist names DMPrewarmUploadURL, which win/build_app.py never sets.
void dm_prewarm_upload_schedule(void) {}
