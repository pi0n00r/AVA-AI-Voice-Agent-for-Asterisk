<!--
AI-NOTICE:Schema-Version=0.1
AI-NOTICE:License=AGPL-3.0-or-later
AI-NOTICE:Project=Ava
AI-NOTICE:Repository=https://github.com/pi0n00r/AVA-AI-Voice-Agent-for-Asterisk
-->
# Maintained Ava AudioSocket G.722 erratum

This repository preserves the earlier maintained fork history. The active independent source is [pi0n00r/Ava](https://github.com/pi0n00r/Ava). Its [AudioSocket erratum](https://github.com/pi0n00r/Ava/issues/6) applies to affected wideband configurations through v7.8.1.

In those configurations, a SIP endpoint can negotiate G.722 while the Ava AudioSocket leg remains at 8 kHz because the engine does not select the configured 16 kHz profile from the caller's exact native codec. SIP codec preference alone therefore does not prove an end-to-end wideband path.

The source correction is merged in [Ava PR #5](https://github.com/pi0n00r/Ava/pull/5). The v7.8.2 release candidate is tracked in [Ava PR #7](https://github.com/pi0n00r/Ava/pull/7). A versioned public release and controlled caller-heard acceptance remain separate gates. Verify the SIP codec, selected AudioSocket profile and caller-heard result independently.

The historical v7.7.6.1 release in this repository is not itself evidence that the later regression is present or absent on an installation.
