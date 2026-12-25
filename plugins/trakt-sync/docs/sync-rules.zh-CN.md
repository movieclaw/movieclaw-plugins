# 同步规则

**改任何同步行为之前先读这份文档。** 它写的是插件现在应有的行为：什么会写到哪里，什么会重复记，什么不会。行为变了，文档和测试要在同一次提交里一起改。

细节另见[历史同步流程](sync-workflow.zh-CN.md)和 [Trakt 分钟精度](trakt-time-contract.zh-CN.md)。

## 最重要的六条

1. **看完由 MovieClaw 判定，不由 Trakt 的 80% 判定。** 阈值是用户在 MovieClaw 里设的（百分比或片尾）。
2. **每次真正看完，在 Trakt 记一条。** 第一次看和重看一样。
3. **没看完，绝不写已看。** 未完成的进度最多报 79.9%，因为 Trakt 会把超过 80% 的停止当成已看。
4. **同一次观看只记一条。** 认的是 MovieClaw 的观看编号（`playback:366` 这种），不是片名，也不是时间。
5. **自己写到 Trakt 的记录，不再导回 MovieClaw。**
6. **较新的手动取消已看，压过更早的观看。**

## 数据从哪里来，到哪里去

| 种类 | 方向 | 触发 | 写到哪里 | 默认 |
| --- | --- | --- | --- | --- |
| 已看（播放） | MovieClaw → Trakt | 看完一次，见下一节 | 「正在观看」关：`/sync/history`，用实际看完的时间。开：`/scrobble/stop` 100%，时间由 Trakt 定；晚到超过 5 分钟、没收到开始事件，或上次结果不明时改用 `/sync/history` | 开 |
| 续播点 | MovieClaw → Trakt | 中途停下 | `/scrobble/stop`，进度最多 79.9%。只在「正在观看」开启时发送，超过 5 分钟不补 | 关 |
| 正在观看 | MovieClaw → Trakt | 开始播放；没收到开始事件时，连续两次进度正常前进也算 | `/scrobble/start`，超过 5 分钟不补 | 关 |
| 手动标记已看 | MovieClaw → Trakt | 在 MovieClaw 点「标记已看」 | `/sync/history`，用点击时间 | 关 |
| 手动取消已看 | MovieClaw → Trakt | 在 MovieClaw 点「取消已看」 | `/sync/history/remove`，**删除这部片或这一集的全部观看记录，包括重看** | 关 |
| 收藏 | MovieClaw → Trakt | 新收藏 | `/sync/watchlist`；取消收藏不移除 | 关 |
| 自动导入已看 | Trakt → MovieClaw | 每 5 分钟查一次 Trakt 有没有变化；有新片入库时；每 30 分钟核对库存 | `playback.sync.import`，保留 Trakt 的观看时间 | 关 |
| 手动历史导入、导出 | 双向 | 用户在历史页扫描并确认 | 同上两个接口 | 手动 |

Trakt 的续播进度、评分和收藏都不会导入 MovieClaw。

**自动导入会改变后面的播放。** 片子入库后，如果 Trakt 上有旧记录，导入会先把它标成已看。于是用户在 MovieClaw 里第一次看它，对 MovieClaw 来说也是重看。

## 怎样算看完

| 情况 | MovieClaw 给的信号 | 插件怎么做 |
| --- | --- | --- |
| 第一次看完 | `playback.completed`，或 `playback.stopped` 带 `completed: true` | 记已看 |
| 重看看完 | **没有完成信号。** 只有普通的 `playback.stopped`：`completed: false`、`played: true`、`position_ms: 0` | 查 MovieClaw 观看目录，确认后记已看 |
| 重看看完，但没收到停止事件 | 进度事件的 `position_ms` 从大于 0 变成 0，之后没有动静 | 6 分钟后查目录，并要求续播点仍是 0；查不到就每 30 分钟再查，满 3 小时放弃。进度又往前走，说明只是拖回开头，作废 |
| 没看完 | `position_ms` 大于 0 | 不记已看 |

### 重看为什么要两个条件

MovieClaw 只在「未看变成已看」的那一刻发完成信号。已经是已看的片子再看完，不会再变，所以没有信号。插件要求下面两条同时成立：

- **`position_ms` 是 0。** 已看的片子越过用户设的完成阈值后，MovieClaw 会清掉续播点。在 95% 的设置下停在 92%，续播点还在，所以不算看完。
- **观看目录（`playback.sync.catalog`）里有这次观看。** 停在开头 5% 以内也会清掉续播点，要靠目录排除。目录只列播到 90% 以后、并且实际看过至少三分之一的观看，直接拖到片尾不算。

目录暂时读不到时，事件照常处理，6 分钟后再查，不影响其他成员。

## 哪些去重，按什么去重

| 情况 | 结果 | 依据 |
| --- | --- | --- |
| MovieClaw 重复投递同一个事件 | 不重复 | 事件 ID |
| 同一次观看先后发出完成、停止两个事件 | 一条 | 观看编号 `watch_source_ids` |
| 换设备接着看，MovieClaw 合并成一次观看 | 一条 | 任意一个观看编号相同 |
| 写入后没收到 Trakt 的回应 | 不重复 | 先查 Trakt 同一部片、同一分钟的记录 |
| 实时发送过的观看又被历史导出扫到 | 不重复 | 观看编号的发送回执 |
| 播放途中手动标记已看，然后看完 | 一条（手动标记那条） | 标记时间晚于本场开始时间 |
| 插件写到 Trakt 的记录被自动导入扫到 | 不导入 | Trakt 历史记录 ID；ID 不明时按片和分钟 |
| 同一条 Trakt 记录多次导入 | 不重复 | Trakt 账号 ID 加历史记录 ID |
| **不同的两次看完** | **两条** | 观看编号不同 |
| **Trakt 上不同时间的重看** | **都导入** | Trakt 历史记录 ID 不同 |
| 同一分钟内两次看完 | Trakt 只留一条，第二条显示为跳过 | Trakt 只保存到分钟 |

续播合并由 MovieClaw 决定：间隔不超过 3 小时，并且新一段从上一段停下的位置附近开始，算同一次观看。看完后从头再放，是新的一次。

## 已知限制

- **离线重看晚于 2 分钟才联网上报：不会自动记到 Trakt。** MovieClaw 这时不发任何事件。它仍在 MovieClaw 的观看记录里，用历史页的「MovieClaw → Trakt」增量同步可以补上。第一次做这个方向的同步会列出全部本地观看记录，不能只选一条。离线第一次看完不受影响。
- **完成阈值设在 90% 以下，或片尾在 90% 之前开始时：** 重看停在阈值和 90% 之间，目录不算看完，插件也不记。第一次看不受影响。
- **完成比例高于 90% 时：** 重看停在 90% 和完成比例之间，3 小时内接着看，再拖回开头停下，会记成看完。MovieClaw 自己的观看记录也把它算作看完，事件里又没有完成比例，插件分不清。
- 目录读取失败或没收到停止事件时，走的是延后核对，不检查「播放途中手动标记已看」，这时可能多一条。

## 每条规则对应的测试

| 规则 | 测试 |
| --- | --- |
| 第一次看完记一条，重复事件不多记 | `test_start_stop_completed_duplicate_is_one_scrobble`、`test_completed_stop_and_completion_pair_is_one_finish` |
| 没看完不记（电影、剧集、实时、延迟、没有开始事件、「正在观看」开和关） | `test_only_movieclaw_completion_marks_watched` |
| 重看看完记一条（电影、剧集、「正在观看」开和关） | `test_finished_rewatch_is_recorded_once` |
| 重看没看完不记，包括 92% 停在 95% 规则下 | `test_unfinished_rewatch_is_not_recorded`、`test_previously_played_flag_does_not_finish_early_rewatch` |
| 先导入旧记录，再在 MovieClaw 看完（真实服务端） | `test_real_rewatch_of_an_imported_title_is_sent_once` |
| 第一次看完后的片尾停止不多记 | `test_first_finish_is_not_repeated_by_its_own_stop_after_the_credits` |
| 换设备续播算一次 | `test_rewatch_resumed_on_another_device_is_one_viewing` |
| 中途停下的进度还在排队时看完，仍记一条 | `test_queued_partial_stop_does_not_hide_the_finish_of_the_same_viewing` |
| 延迟重投保留原时间 | `test_late_rewatch_stop_without_a_start_keeps_its_time`、`test_old_event_preserves_actual_watched_at` |
| 没收到停止事件 | `test_rewatch_without_a_stop_follows_the_catalog`、`test_going_back_to_the_start_then_stopping_early_is_not_recorded`、`test_playback_moving_on_during_the_lookup_cancels_the_check` |
| 目录读不到时不阻塞、不丢失 | `test_catalog_outage_does_not_block_events_or_lose_the_rewatch`、`test_outage_recovery_ignores_a_new_viewing_already_in_progress`、`test_outage_keeps_every_viewing_of_the_same_title` |
| 播放途中手动标记已看，不重复记 | `test_marking_watched_during_the_viewing_is_not_counted_again` |
| 没收到开始事件 | `test_movement_without_an_initial_start_opens_a_single_scrobble`、`test_missing_start_recovers_after_an_abandoned_title_or_same_title_stop` |
| 中途停下和续播 | `test_pause_stop_below_threshold_does_not_create_history` |
| 「正在观看」开、关 | `test_watching_is_off_by_default_but_completed_watches_still_sync`、`test_turning_watching_off_cancels_queued_start_and_clears_owned_status` |
| 响应丢失后不重复写 | `test_lost_stop_response_checks_history_before_retry`、`test_process_exit_after_remote_success_never_blindly_resends` |
| 重启后保留待发和去重 | `test_restart_keeps_queue_and_duplicate_ledger` |
| 实时发送与历史导出共用回执 | `test_native_source_receipt_prevents_export_after_later_stop`、`test_late_native_event_reuses_exported_source_receipt` |
| 自己写的记录不导回，独立重看仍导入 | `test_explicit_history_identifies_only_its_own_viewing`、`test_outbound_native_id_skips_cross_minute_echo_but_keeps_rewatch` |
| 自动导入：入库触发、重启后继续 | `test_late_episode_backdated_updates_and_restart`、`test_scheduler_reacts_to_inventory_and_stops_on_cancel` |
| 手动标记、取消、收藏各有开关 | `test_each_switch_only_enables_its_own_event`、`test_manual_opt_in_per_member_duplicates_unwatch_and_favorite` |
| 取消已看与观看的先后 | `test_unwatch_supersedes_older_playback_and_late_redelivery`、`test_older_unwatch_cannot_remove_a_newer_delivered_watch` |
| 同一分钟只能留一条 | `test_same_minute_watches_are_disclosed_not_counted_as_lossless_export` |
| 成员之间不串账号 | `test_member_isolation_no_admin_fallback` |

`test_documented_tests_exist` 会检查表里的测试都还在。

## 改坏过的地方

| 版本 | 当时的问题 | 漏在哪里 |
| --- | --- | --- |
| 0.5.2 之前 | 自动导入把插件自己写的记录又导回来 | 没区分记录是谁写的 |
| 0.5.3 | 停在 84% 就写已看 | 用了 Trakt 的 80%，没用 MovieClaw 的判定 |
| 0.6.0 | 重看看完不写 Trakt | 只认完成信号，而重看没有这个信号。当时知道这个变化，但只写在发版说明里，没有测试，也没有当成问题解决 |
