// Test data for the *.test.ts files (not loaded by the mod itself): the exact bytes of the files under ../fixtures/.
// The mod's test harness cannot read a repo file, so the text is embedded here; tests/test_selfreload_check_4327.py
// pins every string below to its fixture file byte for byte, and pins the helper's output to the same files.
// Each line is `export const NAME = "<one JSON string>"`.
export const GATE_TAGGED = "ref=abababababababababababababababababababab\ndigest=0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f\nannotation_digest=0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f\nstate=tagged\ntester=sol\nsigner=holder-a\n"
export const GATE_GREEN = "ref=abababababababababababababababababababab\ndigest=0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f\nannotation_digest=0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f\nstate=green\nsigner=holder-a\n"
export const GATE_SOAK = "ref=abababababababababababababababababababab\ndigest=0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f\nannotation_digest=0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f\nstate=soak\nsigner=holder-a\n"
export const REFUSAL_TAGGED_NOT_GREEN = "selfreload_check: refused: tagged, not green: this release is only taken by the seat its tag annotation names as tester\n"
