# Hardware acceptance

**H1 passed on 29 November 2026** for the dedicated SIM7600E-H on Vodafone, firmware `LE11B14SIM7600M22_211104`, using QMI voice control with mono 8 kHz PCM16 over USB. The accepted USB interfaces are AT 02, PCM 04 and QMI 05 on the same physical modem. The integrated two-phone bench used Call Secretary commit `effacc45e3848e9f7c2980baf2157eb8320d0d88` after full modem power loss and reconnection to the same USB port.

| Final H1 check | Observed result |
|---|---|
| Playback after power cycle | The one-phone AT loopback completed and the operator heard the full recording. A separate one-phone QMI run on the same connection completed a 320-byte USB OUT transfer, replayed five seconds of speech and ended with the line idle and PCM off. The operator confirmed clear playback. |
| Integrated controller with a waiting call | Call A connected and the operator heard the recording. QMI reported call B waiting (state 5) while A was active. Call Secretary closed PCM streaming, released A by its QMI call ID and observed B ringing (state 4) on two checks. The operator confirmed B stayed unanswered and continued ringing. |
| Cleanup | After the operator ended B, the line returned to idle, PCM registration was confirmed at 0 and the test process exited successfully. |

Before the power cycle, both AT and QMI tests received PCM but stalled on the first outgoing USB transfer. Opening AT early or late did not change the result. Playback recovered after the power cycle. The underlying cause of the earlier USB OUT stall remains unknown. H2, the live Realtime and private Telegram test, and service deployment remain pending.

## H1 bench results, 23 November 2026

The dedicated SIM7600E-H (`LE11B14SIM7600M22_211104`) registered on the intended SIM. The test used the verified USB AT interface `02` and PCM interface `04` at 8 kHz. The isolated test environment included the control fixes from [PR #24](https://github.com/AlexBomber12/call-secretary/pull/24) and [PR #25](https://github.com/AlexBomber12/call-secretary/pull/25).

| Check | Observed result |
|---|---|
| Incoming answer, recording, playback and release | Call Secretary answered the dedicated SIM, captured 250 frames from five seconds of speech and replayed an intelligible phrase. The application released the call. |
| Simultaneous capture and playback | On a repeat, the operator heard both test phrases clearly, including the second phrase spoken over playback of the first. In the previous run the second phrase was inaudible despite receiving the expected frame count. Keep this intermittent result in the pilot audio evaluation. |
| Local fallback and release | Missing API settings triggered the Italian eSpeak NG phrase. The operator heard it in full and reported synthetic-sounding speech. The phone disconnected automatically, the modem returned to idle and the test made zero provider connections. |
| USB reconnect | After physical removal the old AT channel closed. After plugging the modem into the same port, both USB interfaces returned and the SIM registered again. A fresh invocation of `modem-audio-test` recorded and replayed a phrase that the operator heard. |
| Second incoming and indexed release | The second handset received busy on a two-phone attempt. The first handset stayed connected after Call Secretary lost its active snapshot. A later trace kept showing the active call and did not show a waiting row. The network call-waiting query did not finish, so provisioning is unknown. Selective release with `AT+CHLD=1x` remains unverified on this firmware and SIM. |

At this stage the second incoming call and safe selective release were still pending.

## QMI bench follow-up, 28 November 2026

The operator enabled call waiting on the dedicated SIM. The network returned voice enabled. With A active and B waiting, AT+CHLD=13 ended A and the modem connected B automatically. When A disconnected from the handset in a control run, B kept ringing.

QMI Get All Call Info, Answer Call and End Call worked on the dedicated modem. End Call for A disconnected A and left B unanswered, which the operator confirmed. The result repeated while USB PCM captured and replayed an intelligible phrase on A. The bench PCM process reached its shutdown timeout. A separate check confirmed an idle line and PCM registration already at zero.

The integrated controller answered A through QMI and confirmed 8 kHz USB PCM registration. The operator heard no playback. In the one-phone retry, the host received 960 bytes before the first write and continued receiving while the write was pending. The first 320-byte USB OUT transfer had no successful completion and was unlinked during cleanup. No USB protocol errors or capture drops were recorded. QMI released the call. The trace locates the playback failure at the USB transfer and leaves its cause open.

The SIMCom note uses the AT `VOICE CALL: BEGIN` indication before PCM registration on an incoming call. The integrated QMI path uses the QMI conversation state. In the controlled comparison, the AT indication was observed before PCM enable with the port opened early. The first USB OUT stalled in both the early and late runs. [SIMCom USB Audio Application Note V3.00, section 2.2](https://momoiot.co.kr/wp-content/uploads/2022/04/SIM7100_SIM7500_SIM7600_SIM7800-Series_USB-AUDIO_Application-Note_V3.00.pdf)

## Test procedure

`call-secretary modem-inspect` lists serial devices without opening any port. Only after identifying the dedicated new modem, use `modem-inspect --device /dev/serial/by-id/…` to issue bounded read-only queries. Linux requires `fuser` (psmisc) and an unclaimed, stable device path. Never select the existing SMS modem.

`call-secretary hardware-checklist` emits H1/H2 with every item explicitly untested. The inventory is private operational output, not something to paste into a public issue.

H1 requires actual incoming answer/hangup, simultaneous USB capture/playback and reconnection with the intended SIM/firmware. H2 compares all family forwarding paths, same/hidden caller ID, and evidence for the original called recipient. Missing original-recipient metadata selects the ask-recipient mode; a generic forwarding notification does not select a person.

The read-only modem inspector does not answer calls. On Ubuntu, use the active audio test with the phone service stopped and only the dedicated modem available for the test. Supply its stable AT and PCM device paths.

```sh
call-secretary modem-audio-test --control /dev/serial/by-path/AT_PORT --audio /dev/serial/by-path/PCM_PORT
```

The command verifies that AT interface 02 and PCM interface 04 belong to the same SIM7600. Call the dedicated SIM within 60 seconds, speak for five seconds when prompted and listen for the recorded phrase. Let the command end the call, and record whether the phrase was intelligible. Audio stays in memory. The command uses neither OpenAI nor Telegram and leaves the H1 setting to the operator.

Repeat on the intended firmware and check simultaneous speech, waiting-call handling, hangup, the local failure prompt and reconnection. Record the exact modem variant, firmware and paths. The [phone runtime](server-operations.md) requires explicit H1 configuration. The USB rule stays an uninstalled template targeting only the dedicated modem.
