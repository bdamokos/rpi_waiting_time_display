# Changelog

## [Unreleased](https://github.com/bdamokos/rpi_waiting_time_display/tree/HEAD)

[Full Changelog](https://github.com/bdamokos/rpi_waiting_time_display/compare/v0.3.1...HEAD)

**Implemented enhancements:**

- Allow Home Assistant events to queue a different target screen after a
  configurable delay, with the full display duration starting when a
  lower-priority claim actually becomes visible.
- Allow individual Home Assistant triggers to require continuous activity
  before claiming the display.

**Fixed bugs:**

- Refresh bus data when another screen releases the display, so weather no
  longer briefly replaces the buses.
- Show "Weather unavailable" instead of failing when the weather provider is
  unreachable, and never show placeholder readings as real weather.

## [v0.3.1](https://github.com/bdamokos/rpi_waiting_time_display/tree/v0.3.1) (2026-07-16)

[Full Changelog](https://github.com/bdamokos/rpi_waiting_time_display/compare/v0.3.0...v0.3.1)

**Fixed bugs:**

- Accept list-based Waveshare partial-update buffers without converting them
  through the driver twice.
- Pad the validated 250x120 network frame to the physical panel's 122x250
  hardware buffer after rotation.

## [v0.3.0](https://github.com/bdamokos/rpi_waiting_time_display/tree/v0.3.0) (2026-07-15)

[Full Changelog](https://github.com/bdamokos/rpi_waiting_time_display/compare/v0.2.6...v0.3.0)

**Implemented enhancements:**

- Add a hardware-free render server that preserves the existing collection,
  scheduling, arbitration, rendering, and plugin paths.
- Add a minimal authenticated e-paper client with one-second polling,
  freshness/content validation, ETag/sequence semantics, offline retention,
  and systemd notify/watchdog integration.
- Add native and hardened container deployment assets, health/readiness APIs,
  migration and rollback guidance, and private-extension-safe release gates.

**Merged pull requests:**

- Add split render server and display client architecture [#137](https://github.com/bdamokos/rpi_waiting_time_display/pull/137)

## [v0.2.0](https://github.com/bdamokos/rpi_waiting_time_display/tree/v0.2.0) (2025-01-12)

[Full Changelog](https://github.com/bdamokos/rpi_waiting_time_display/compare/v0.1.1...v0.2.0)

**Closed issues:**

- Finish the configuration wizard [\#26](https://github.com/bdamokos/rpi_waiting_time_display/issues/26)

**Merged pull requests:**

- Bump pillow from 11.0.0 to 11.1.0 [\#32](https://github.com/bdamokos/rpi_waiting_time_display/pull/32) ([dependabot[bot]](https://github.com/apps/dependabot))
- Bump niquests from 3.12.0 to 3.12.1 [\#31](https://github.com/bdamokos/rpi_waiting_time_display/pull/31) ([dependabot[bot]](https://github.com/apps/dependabot))

## [v0.1.1](https://github.com/bdamokos/rpi_waiting_time_display/tree/v0.1.1) (2025-01-05)

[Full Changelog](https://github.com/bdamokos/rpi_waiting_time_display/compare/v0.1.0...v0.1.1)

**Implemented enhancements:**

- Add schedule fallback for providers with realtime endpoints [\#29](https://github.com/bdamokos/rpi_waiting_time_display/issues/29)
- Make lines optional for public transit monitoring [\#21](https://github.com/bdamokos/rpi_waiting_time_display/issues/21)
- Add sunshine hours/precipitation in weather mode [\#20](https://github.com/bdamokos/rpi_waiting_time_display/issues/20)
- Flight mode display should look the same when no AeroAPI is provided [\#17](https://github.com/bdamokos/rpi_waiting_time_display/issues/17)
- Add support for other temperature units [\#15](https://github.com/bdamokos/rpi_waiting_time_display/issues/15)
- Make the updater configurable to only update to new releases [\#13](https://github.com/bdamokos/rpi_waiting_time_display/issues/13)
- ✨ Weather Mode: Add sunshine hours coverage [\#9](https://github.com/bdamokos/rpi_waiting_time_display/issues/9)

**Fixed bugs:**

- Sunshine and rain hours display overlaps waiting times [\#19](https://github.com/bdamokos/rpi_waiting_time_display/issues/19)
- Negative or empty waiting times should not be displayed [\#11](https://github.com/bdamokos/rpi_waiting_time_display/issues/11)

**Closed issues:**

- Test schedule mode [\#28](https://github.com/bdamokos/rpi_waiting_time_display/issues/28)
- Make display of public transit toggleable [\#27](https://github.com/bdamokos/rpi_waiting_time_display/issues/27)
- Integrate alternative weather APIs [\#14](https://github.com/bdamokos/rpi_waiting_time_display/issues/14)

**Merged pull requests:**

- Fixes \#17, fix aeroapi usage calculation to only include current \(billing\) month [\#25](https://github.com/bdamokos/rpi_waiting_time_display/pull/25) ([bdamokos](https://github.com/bdamokos))
- Improve sunshine hours and precipitation display [\#24](https://github.com/bdamokos/rpi_waiting_time_display/pull/24) ([bdamokos](https://github.com/bdamokos))
- Bdamokos/issue21 [\#23](https://github.com/bdamokos/rpi_waiting_time_display/pull/23) ([bdamokos](https://github.com/bdamokos))
- Add OpenMeteo API [\#18](https://github.com/bdamokos/rpi_waiting_time_display/pull/18) ([bdamokos](https://github.com/bdamokos))
- Bump charset-normalizer from 3.4.0 to 3.4.1 [\#16](https://github.com/bdamokos/rpi_waiting_time_display/pull/16) ([dependabot[bot]](https://github.com/apps/dependabot))

## [v0.1.0](https://github.com/bdamokos/rpi_waiting_time_display/tree/v0.1.0) (2024-12-25)

[Full Changelog](https://github.com/bdamokos/rpi_waiting_time_display/compare/05e17db89f4c8117efc663fc32ecad40bb879be0...v0.1.0)

**Implemented enhancements:**

- Debug .env interface doesn't link to homepage [\#5](https://github.com/bdamokos/rpi_waiting_time_display/issues/5)

**Fixed bugs:**

- 🐛 Mock colour display regression: incorrect color rendering [\#10](https://github.com/bdamokos/rpi_waiting_time_display/issues/10)
- 🐛 Weather Mode: QR code overlaps moon phase icon [\#8](https://github.com/bdamokos/rpi_waiting_time_display/issues/8)

**Merged pull requests:**

- Bump urllib3 from 2.2.3 to 2.3.0 [\#4](https://github.com/bdamokos/rpi_waiting_time_display/pull/4) ([dependabot[bot]](https://github.com/apps/dependabot))



\* *This Changelog was automatically generated by [github_changelog_generator](https://github.com/github-changelog-generator/github-changelog-generator)*
