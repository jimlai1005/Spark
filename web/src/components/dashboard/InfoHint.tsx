"use client";
import { useEffect, useId, useRef, useState } from "react";

/**
 * 最小說明提示：小圖示按鈕＋浮動說明（repo 內沒有現成 tooltip 元件）。
 *
 * - 不佔版面：說明元素 `position: absolute`（不撐開列高），收起時 `hidden`（display:none）。
 *   元素永遠在 DOM 內、按鈕的 `aria-describedby` 永遠指向它（`hidden` 元素仍可被
 *   aria-describedby 引用，螢幕閱讀器在 focus 時讀得到）。
 * - 開啟來源三種，任一成立即顯示：滑鼠移入（只認 mouse 指標，觸控不觸發模擬 hover）、
 *   鍵盤 focus（滑鼠點擊造成的 focus 不算，否則觸控「再點一次收起」會被 focus 卡住）、
 *   點擊（pin，觸控裝置的主要入口）。
 * - 收起：移出／失焦／再點一次／Esc／點元件外部。
 */
export function InfoHint({ text, label }: { text: string; label: string }) {
  const id = useId();
  const [hover, setHover] = useState(false);
  const [focus, setFocus] = useState(false);
  const [pinned, setPinned] = useState(false);
  const pointerFocus = useRef(false);
  const wrap = useRef<HTMLSpanElement>(null);
  const open = hover || focus || pinned;

  useEffect(() => {
    if (!open) return;
    const close = () => { setHover(false); setFocus(false); setPinned(false); };
    const onKey = (ev: KeyboardEvent) => { if (ev.key === "Escape") close(); };
    const onDown = (ev: PointerEvent) => {
      if (wrap.current && !wrap.current.contains(ev.target as Node)) close();
    };
    document.addEventListener("keydown", onKey);
    document.addEventListener("pointerdown", onDown);
    return () => {
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("pointerdown", onDown);
    };
  }, [open]);

  return (
    <span className="dash-hint" ref={wrap}>
      <button
        type="button"
        className="dash-hint-btn"
        aria-label={label}
        aria-describedby={id}
        onPointerEnter={(ev) => { if (ev.pointerType === "mouse") setHover(true); }}
        onPointerLeave={(ev) => { if (ev.pointerType === "mouse") setHover(false); }}
        onPointerDown={() => { pointerFocus.current = true; }}
        onFocus={() => {
          if (!pointerFocus.current) setFocus(true);
          pointerFocus.current = false;
        }}
        onBlur={() => { pointerFocus.current = false; setFocus(false); setPinned(false); }}
        onClick={() => setPinned((p) => !p)}
      >
        <span aria-hidden="true">ⓘ</span>
      </button>
      <span id={id} role="tooltip" className="dash-hint-pop" hidden={!open}>
        {text}
      </span>
    </span>
  );
}
