import type { ThemeDefinition } from "@movieclaw/theme-sdk";
import { SegmentShortsHero } from "./SegmentShortsHero";

/**
 * segment-shorts 主题定义：保留银玻璃侧栏与液态玻璃底栏，仅挂接 libraryHero 坑位，
 * 将宿主预切片段以沉浸式播放器与单行海报轨呈现到媒体库（/library）顶部。
 */
const segmentShortsTheme: ThemeDefinition = {
  slots: {
    libraryHero: SegmentShortsHero,
  },
  pages: {},
};

export default segmentShortsTheme;
