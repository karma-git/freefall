use std::process::Command;

#[test]
fn help_explains_the_simulated_desktop_without_contacting_a_brain() {
    for flag in ["-h", "--help"] {
        let out = Command::new(env!("CARGO_BIN_EXE_freefall-linux"))
            .arg(flag)
            .output()
            .unwrap();
        assert!(out.status.success());
        assert!(out.stderr.is_empty());
        let help = String::from_utf8(out.stdout).unwrap();
        assert!(help.contains("[--fake]"));
        assert!(help.contains("simulated desktop"));
        assert!(help.contains("model"));
        assert!(help.contains("--max-width"));
        assert!(help.contains("--window-session"));
        assert!(help.contains("--then"));
    }
    let bad = Command::new(env!("CARGO_BIN_EXE_freefall-linux"))
        .arg("--unknown")
        .output()
        .unwrap();
    assert_eq!(bad.status.code(), Some(2));
    assert!(String::from_utf8(bad.stderr).unwrap().contains("unknown argument"));
}
