fn main() {
    println!("cargo:rerun-if-changed=src/jpeg_native.c");

    cc::Build::new()
        .file("src/jpeg_native.c")
        .warnings(true)
        .compile("gigaview_prepare_jpeg_native");

    println!("cargo:rustc-link-lib=jpeg");
}
