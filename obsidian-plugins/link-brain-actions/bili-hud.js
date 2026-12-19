// Bilibili 全屏，样稿的控件和样式隔离在 shadow root 内。
      const DM_SVG_ON = `
        <path d="M8.5 3.6 10.8 6M15.5 3.6 13.2 6" stroke="currentColor" stroke-width="1.65" stroke-linecap="round"/>
        <path d="M19.5 11.4V8.6A2.6 2.6 0 0 0 16.9 6H6.6A2.6 2.6 0 0 0 4 8.6v7.8A2.6 2.6 0 0 0 6.6 19h5.6" stroke="currentColor" stroke-width="1.65" stroke-linecap="round"/>
        <text x="11.2" y="15.2" text-anchor="middle" fill="currentColor" font-size="9.5" font-weight="700" font-family="-apple-system,PingFang SC,Microsoft YaHei,sans-serif">弹</text>
        <circle cx="17.6" cy="17.4" r="3.6" fill="currentColor"/>
        <path d="M16 17.4l1.1 1.1 2.2-2.2" stroke="#111" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>
      `;
      const DM_SVG_OFF = `
        <path d="M8.5 3.6 10.8 6M15.5 3.6 13.2 6" stroke="currentColor" stroke-width="1.65" stroke-linecap="round"/>
        <path d="M19.5 11.4V8.6A2.6 2.6 0 0 0 16.9 6H6.6A2.6 2.6 0 0 0 4 8.6v7.8A2.6 2.6 0 0 0 6.6 19h5.6" stroke="currentColor" stroke-width="1.65" stroke-linecap="round"/>
        <text x="11.2" y="15.2" text-anchor="middle" fill="currentColor" font-size="9.5" font-weight="700" font-family="-apple-system,PingFang SC,Microsoft YaHei,sans-serif">弹</text>
        <circle cx="17.6" cy="17.4" r="3.3" stroke="currentColor" stroke-width="1.5"/>
        <line x1="15.4" y1="15.2" x2="19.8" y2="19.6" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/>
      `;
const template = `
<style>
[hidden]{display:none!important}*{box-sizing:border-box}
button,input{font:inherit;border:0;background:none;color:inherit;padding:0}
button{cursor:pointer}
.stage-frame{--cinema-accent:white;color:white;font:14px system-ui}
    .hud-top {
      position: absolute;
      inset: 0 0 auto 0;
      z-index: 8;
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 18px 24px 36px;
      background: linear-gradient(to bottom, rgb(0 0 0 / 0.58) 0%, rgb(0 0 0 / 0.16) 58%, transparent 100%);
      pointer-events: none;
      opacity: 0;
    }
    .stage-frame.hud-on .hud-top { opacity: 1; }
    .hud-top-title {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      font-size: 14px;
      font-weight: 500;
      color: rgb(255 255 255 / 0.9);
      text-shadow: 0 1px 3px rgb(0 0 0 / 0.7);
    }
    .hud-top-badge {
      font-size: 11px;
      padding: 2px 7px;
      border-radius: 6px;
      background: rgb(255 255 255 / 0.12);
      color: rgb(255 255 255 / 0.8);
      font-variant-numeric: tabular-nums;
    }
    .hud-top-actions {
      display: flex;
      align-items: center;
      gap: 4px;
      pointer-events: auto;
    }
    .stage-frame:not(.hud-on) .hud-top-actions {
      pointer-events: none;
    }
    .fav-btn[aria-pressed="true"] {
      color: #ff5c77;
    }
    .fav-btn[aria-pressed="true"] svg path {
      fill: currentColor;
    }

    
    .hud-bottom {
      position: absolute;
      inset: auto 0 0 0;
      z-index: 9;
      padding: 46px 16px 7px;
      background: linear-gradient(
        to top,
        rgb(0 0 0 / 0.82) 0%,
        rgb(0 0 0 / 0.44) 40%,
        rgb(0 0 0 / 0.12) 74%,
        transparent 100%
      );
      opacity: 0;
      pointer-events: none;
      transform: translateY(6px);
    }
    .stage-frame.hud-on .hud-bottom {
      opacity: 1;
      pointer-events: auto;
      transform: translateY(0);
    }
    @media (prefers-reduced-motion: no-preference) {
      .hud-top { transition: opacity 0.22s ease; }
      .hud-bottom { transition: opacity 0.22s ease, transform 0.22s ease; }
    }

    
    .scrub-above-time {
      display: none;
      align-items: center;
      justify-content: space-between;
      padding: 0 2px 3px;
      font-size: 11.5px;
      font-variant-numeric: tabular-nums;
      color: rgb(255 255 255 / 0.62);
      letter-spacing: 0.02em;
    }
    .scrub-above-time strong {
      color: rgb(255 255 255 / 0.9);
      font-weight: 500;
    }
    .stage-frame[data-line="full"] .scrub-above-time {
      display: flex;
    }
    .stage-frame[data-line="full"] .scrub-edge-time {
      display: none;
    }

    
    .scrub-row {
      display: flex;
      align-items: center;
      gap: 10px;
      margin-bottom: 2px;
      padding: 0 2px;
    }
    .scrub-edge-time {
      font-size: 11.5px;
      color: rgb(255 255 255 / 0.8);
      font-variant-numeric: tabular-nums;
      white-space: nowrap;
      flex: 0 0 auto;
      letter-spacing: 0.02em;
    }
    .scrub-edge-time.is-end { color: rgb(255 255 255 / 0.52); }
    .scrub-wrap {
      position: relative;
      flex: 1;
      height: 12px;
      display: flex;
      align-items: center;
      cursor: pointer;
      touch-action: none;
    }
    .scrub-track {
      position: relative;
      width: 100%;
      height: 3px;
      border-radius: 999px;
      background: rgb(255 255 255 / 0.2);
    }
    @media (prefers-reduced-motion: no-preference) {
      .scrub-track { transition: height 0.14s ease; }
    }
    @media (hover: hover) {
      .scrub-wrap:hover .scrub-track,
      .scrub-wrap.is-dragging .scrub-track { height: 5px; }
    }
    .scrub-buffer {
      position: absolute;
      inset: 0 auto 0 0;
      border-radius: 999px;
      background: rgb(255 255 255 / 0.18);
      pointer-events: none;
    }
    .scrub-fill {
      position: absolute;
      inset: 0 auto 0 0;
      border-radius: 999px;
      background: var(--cinema-accent);
      pointer-events: none;
    }
    .scrub-thumb {
      position: absolute;
      top: 50%;
      width: 10px;
      height: 10px;
      border-radius: 50%;
      background: var(--cinema-accent);
      box-shadow: 0 0 8px rgb(0 0 0 / 0.5);
      transform: translate(-50%, -50%) scale(0.8);
      pointer-events: none;
    }
    @media (prefers-reduced-motion: no-preference) {
      .scrub-thumb { transition: transform 0.14s ease; }
    }
    @media (hover: hover) {
      .scrub-wrap:hover .scrub-thumb,
      .scrub-wrap.is-dragging .scrub-thumb { transform: translate(-50%, -50%) scale(1.15); }
    }
    .scrub-preview {
      position: absolute;
      bottom: 20px;
      transform: translateX(-50%);
      padding: 3px 8px;
      border-radius: 6px;
      background: rgb(16 16 20 / 0.9);
      border: 1px solid rgb(255 255 255 / 0.12);
      color: #fff;
      font-size: 11.5px;
      font-variant-numeric: tabular-nums;
      white-space: nowrap;
      pointer-events: none;
      opacity: 0;
    }
    .scrub-preview.is-show { opacity: 1; }

    
    .hud-bar {
      display: grid;
      grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr);
      align-items: center;
      gap: 12px;
      min-height: 34px;
    }
    .hud-left {
      display: flex;
      align-items: center;
      justify-content: flex-start;
      gap: 4px;
    }
    .hud-center {
      display: flex;
      align-items: center;
      justify-content: center;
      min-width: 0;
    }
    .hud-right {
      display: flex;
      align-items: center;
      justify-content: flex-end;
      gap: 4px;
    }

    
    @media (max-width: 620px) {
      .hud-bar {
        display: flex;
        justify-content: space-between;
        gap: 8px;
      }
      .hud-left, .hud-right { flex: 0 0 auto; }
      .hud-center { flex: 1 1 auto; }
    }

    
    .hud-btn {
      position: relative;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-inline-size: 34px;
      min-block-size: 34px;
      padding: 0;
      border: 0;
      border-radius: 8px;
      background: transparent;
      color: rgb(255 255 255 / 0.84);
      cursor: pointer;
      flex: 0 0 auto;
    }
    .hud-btn svg { width: 19px; height: 19px; }
    .hud-btn.dm-tv-btn svg { width: 21px; height: 21px; }
    .hud-btn.dm-tv-btn[aria-pressed="false"] { color: rgb(255 255 255 / 0.44); }

    
    .hud-btn.speed-btn {
      min-inline-size: 38px;
      padding: 0 6px;
      font-size: 12.5px;
      font-weight: 600;
      font-variant-numeric: tabular-nums;
      letter-spacing: -0.01em;
    }
    .hud-btn.speed-btn.is-changed {
      color: var(--cinema-accent);
    }

    
    .hud-btn.loop-btn[aria-pressed="true"] {
      color: var(--cinema-accent);
    }
    .hud-btn.loop-btn[aria-pressed="true"]::after {
      content: "";
      position: absolute;
      bottom: 3px;
      left: 50%;
      width: 4px;
      height: 4px;
      border-radius: 50%;
      background: var(--cinema-accent);
      transform: translateX(-50%);
    }

    @media (hover: hover) {
      .hud-btn:hover {
        color: #fff;
        background: rgb(255 255 255 / 0.1);
      }
    }
    .hud-btn:focus-visible { outline: 2px solid #fff; outline-offset: 2px; }
    @media (pointer: coarse) {
      .hud-btn { min-inline-size: 40px; min-block-size: 40px; }
    }

    
    .vol-inline {
      display: inline-flex;
      align-items: center;
    }
    .vol-slider-box {
      width: 0;
      overflow: hidden;
      display: flex;
      align-items: center;
    }
    @media (prefers-reduced-motion: no-preference) {
      .vol-slider-box { transition: width 0.2s cubic-bezier(0.22, 1, 0.36, 1), margin 0.2s ease; }
    }
    @media (hover: hover) {
      .vol-inline:hover .vol-slider-box,
      .vol-inline:focus-within .vol-slider-box {
        width: 56px;
        margin: 0 6px 0 2px;
      }
    }
    .vol-slider {
      width: 52px;
      height: 3px;
      accent-color: var(--cinema-accent);
      cursor: pointer;
    }

    
    .dm-stealth {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      height: 30px;
      width: 112px;
      max-width: 100%;
      padding: 0 12px;
      border: 0;
      border-radius: 999px;
      background: transparent;
      cursor: text;
      overflow: hidden;
    }
    @media (prefers-reduced-motion: no-preference) {
      .dm-stealth {
        transition: width 0.26s cubic-bezier(0.22, 1, 0.36, 1),
                    background-color 0.2s ease;
      }
    }
    .dm-stealth input {
      flex: 1;
      min-width: 0;
      height: 28px;
      border: 0;
      outline: none;
      background: transparent;
      color: rgb(255 255 255 / 0.94);
      font-size: 12.5px;
      text-align: center;
      caret-color: var(--cinema-accent);
    }
    .dm-stealth input::placeholder { color: rgb(255 255 255 / 0.32); }
    @media (prefers-reduced-motion: no-preference) {
      .dm-stealth input::placeholder { transition: color 0.18s ease; }
    }

    .dm-stealth-send {
      flex: 0 0 auto;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      width: 0;
      height: 22px;
      padding: 0;
      border: 0;
      border-radius: 50%;
      background: transparent;
      color: rgb(255 255 255 / 0.84);
      cursor: pointer;
      opacity: 0;
      overflow: hidden;
      pointer-events: none;
    }
    @media (prefers-reduced-motion: no-preference) {
      .dm-stealth-send { transition: width 0.16s ease, opacity 0.16s ease, background-color 0.15s ease; }
    }

    @media (hover: hover) {
      .dm-stealth:hover:not(:focus-within) {
        width: 156px;
        background: rgb(255 255 255 / 0.045);
      }
      .dm-stealth:hover:not(:focus-within) input::placeholder { color: rgb(255 255 255 / 0.56); }
    }
    .dm-stealth:focus-within,
    .dm-stealth.has-text {
      width: min(260px, 34vw);
      background: rgb(255 255 255 / 0.085);
      backdrop-filter: blur(8px);
    }
    .dm-stealth:focus-within input,
    .dm-stealth.has-text input { text-align: left; }
    .dm-stealth:focus-within input::placeholder { color: rgb(255 255 255 / 0.42); }
    .dm-stealth.has-text .dm-stealth-send {
      width: 22px;
      opacity: 1;
      pointer-events: auto;
    }
    @media (hover: hover) {
      .dm-stealth.has-text .dm-stealth-send:hover {
        background: rgb(255 255 255 / 0.16);
        color: #fff;
      }
    }

.dm-stealth:has(input:not(:placeholder-shown)) .dm-stealth-send{opacity:1;width:26px;pointer-events:auto}
.hud-top-title{min-width:0;flex:1}.hud-top-actions{flex:none}.hud-right button:hover{background:#ffffff18}
#top-title{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.dm-stealth input::placeholder{color:rgb(255 255 255 / .64)}
.dm-stealth:hover:not(:focus-within) input::placeholder,.dm-stealth:focus-within input::placeholder{color:rgb(255 255 255 / .8)}
@media (min-width: 900px){
  .stage-frame{font-size:18px}
  .hud-top-title{font-size:18px}
  .hud-top-badge{font-size:14px}
  .hud-bottom{padding:46px 22px 15px}
  .hud-btn,.hud-btn.speed-btn{min-inline-size:44px;min-block-size:44px}
  .hud-btn svg{width:26px;height:26px}
  .hud-btn.dm-tv-btn svg{width:28px;height:28px}
  .hud-btn.speed-btn,.dm-stealth input{font-size:16px}
  .dm-stealth{width:144px;height:38px}
  .scrub-edge-time,.scrub-preview{font-size:15px}
  .scrub-wrap{height:18px}
  .scrub-track{height:4px}
  .scrub-thumb{width:12px;height:12px}
}
</style><div class="stage-frame hud-on" data-line="edge">
      <div class="hud-top">
        <div class="hud-top-title">
          <span class="hud-top-badge" id="top-badge"></span>
          <span id="top-title"></span>
        </div>
        <div class="hud-top-actions">
          <button type="button" class="hud-btn fav-btn" id="btn-fav" aria-pressed="false" aria-label="收藏" title="收藏 (S)">
            <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
              <path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z"/>
            </svg>
          </button>
        </div>
      </div>

      
      <div class="hud-bottom" id="hud-bottom">
        <div class="scrub-above-time">
          <span><strong id="above-cur">06:18</strong> / <span id="above-dur">30:44</span></span>
        </div>
        <div class="scrub-row">
          <span class="scrub-edge-time" id="edge-cur">06:18</span>
          <div class="scrub-wrap" id="scrub-wrap" role="slider" aria-label="播放进度" aria-valuemin="0" aria-valuemax="1844" aria-valuenow="378" tabindex="0">
            <div class="scrub-track">
              <div class="scrub-buffer" style="width: 58%;"></div>
              <div class="scrub-fill" id="scrub-fill" style="width: 20.5%;"></div>
              <div class="scrub-thumb" id="scrub-thumb" style="left: 20.5%;"></div>
            </div>
            <div class="scrub-preview" id="scrub-preview">
              <span id="scrub-preview-time">06:18</span>
            </div>
          </div>
          <span class="scrub-edge-time is-end" id="edge-dur">30:44</span>
        </div>

        
        <div class="hud-bar" id="hud-toolbar" role="toolbar" focusgroup="toolbar wrap" aria-label="播放器控制栏">
          <div class="hud-left" role="group" aria-label="播放控制">
            <button type="button" class="hud-btn" id="btn-play" aria-label="暂停" title="播放 / 暂停 (Space)">
              <svg id="ico-play" aria-hidden="true" viewBox="0 0 24 24" fill="currentColor"><path d="M6 5h4v14H6zm8 0h4v14h-4z"/></svg>
            </button>

            <div class="vol-inline">
              <button type="button" class="hud-btn" id="btn-mute" aria-label="静音" title="音量 / 静音">
                <svg id="ico-vol" aria-hidden="true" viewBox="0 0 24 24" fill="currentColor">
                  <path d="M3 9v6h4l5 5V4L7 9H3zm13.5 3c0-1.77-1.02-3.29-2.5-4.03v8.05c1.48-.73 2.5-2.25 2.5-4.02zM14 3.23v2.06c2.89.86 5 3.54 5 6.71s-2.11 5.85-5 6.71v2.06c4.01-.91 7-4.49 7-8.77s-2.99-7.86-7-8.77z"/>
                </svg>
              </button>
              <div class="vol-slider-box">
                <input type="range" class="vol-slider" id="vol-range" min="0" max="100" value="80" aria-label="音量" />
              </div>
            </div>

            <button type="button" class="hud-btn loop-btn" id="btn-loop" aria-pressed="false" aria-label="单曲循环" title="单曲循环 (L)">
              <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
                <path d="M17 2l4 4-4 4"/><path d="M3 11v-1a4 4 0 0 1 4-4h14"/>
                <path d="M7 22l-4-4 4-4"/><path d="M21 13v1a4 4 0 0 1-4 4H3"/>
                <path d="M12.2 9.5v5M10.9 10.6l1.3-1.1" stroke-width="1.75"/>
              </svg>
            </button>

            <button type="button" class="hud-btn speed-btn" id="btn-speed" aria-label="播放倍速" title="播放倍速">1×</button>
          </div>

          
          <div class="hud-center">
            <label class="dm-stealth" id="dm-stealth">
              <input type="text" id="dm-input" placeholder="发弹幕…" autocomplete="off" aria-label="发弹幕" />
              <button type="button" class="dm-stealth-send" id="dm-send-btn" aria-label="发送弹幕" title="回车发送">
                <svg width="13" height="13" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                  <polyline points="9 10 4 15 9 20"/><path d="M20 4v7a4 4 0 0 1-4 4H4"/>
                </svg>
              </button>
            </label>
          </div>

          
          <div class="hud-right" role="group" aria-label="弹幕与视图">
            <button type="button" class="hud-btn dm-tv-btn" id="btn-dm-toggle" aria-pressed="true" aria-label="开关弹幕" title="开关弹幕 (D)">
              <svg id="ico-dm-toggle" aria-hidden="true" viewBox="0 0 24 24" fill="none"></svg>
            </button>

            <button type="button" class="hud-btn dm-tv-btn" id="btn-dm-cfg" aria-label="弹幕设置" title="弹幕设置">
              <svg aria-hidden="true" viewBox="0 0 24 24" fill="none">
                <path d="M8.5 3.6 10.8 6M15.5 3.6 13.2 6" stroke="currentColor" stroke-width="1.65" stroke-linecap="round"/>
                <path d="M19.5 11.2V8.6A2.6 2.6 0 0 0 16.9 6H6.6A2.6 2.6 0 0 0 4 8.6v7.8A2.6 2.6 0 0 0 6.6 19h5.2" stroke="currentColor" stroke-width="1.65" stroke-linecap="round"/>
                <text x="11.2" y="15.2" text-anchor="middle" fill="currentColor" font-size="9.5" font-weight="700" font-family="-apple-system,PingFang SC,Microsoft YaHei,sans-serif">弹</text>
                <g transform="translate(17.5, 17.5)" stroke="currentColor" stroke-width="1.5" stroke-linecap="round">
                  <circle cx="0" cy="0" r="2.1"/>
                  <path d="M0-3.8v1M0 2.8v1M-3.8 0h1M2.8 0h1M-2.7-2.7l.7.7M2 2l.7.7M2.7-2.7l-.7.7M-2 2l-.7.7"/>
                </g>
              </svg>
            </button>

            <button type="button" class="hud-btn" id="btn-episodes" aria-label="选集列表" title="选集列表">
              <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                <line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/>
                <circle cx="4" cy="6" r="1" fill="currentColor"/><circle cx="4" cy="12" r="1" fill="currentColor"/><circle cx="4" cy="18" r="1" fill="currentColor"/>
              </svg>
            </button>

            <button type="button" class="hud-btn" id="btn-pip" aria-pressed="false" aria-label="小窗播放" title="小窗播放（画中画）">
              <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
                <rect x="2.5" y="4.5" width="19" height="15" rx="2.2"/>
                <rect x="11.5" y="11" width="7.2" height="5.5" rx="1" fill="currentColor" stroke="none"/>
              </svg>
            </button>

            <button type="button" class="hud-btn" id="btn-exit-fs" aria-label="退出全屏" title="退出全屏 (F / Esc)">
              <svg aria-hidden="true" viewBox="0 0 22 22" fill="currentColor">
                <path d="M7 4h2v5H4V7h3V4zm8 0v3h3v2h-5V4h2zM4 13h5v5H7v-3H4v-2zm9 0h5v2h-3v3h-2v-5z"/>
              </svg>
            </button>
          </div>
        </div>
      </div>
</div>`;
module.exports = function cinema({media,video:v,bar,ctl,plugin,meta,panel,say,readStar}) {
  const doc = media.ownerDocument, win = doc.defaultView, ws = plugin.app.workspace;
  const {fsField:field,fsBtn,fsRetryBtn:retry,toggleBtn,menuBtn,itemId} = ctl;
  const observer = new win.MutationObserver(sync);
  let close;
  function sync() {
    const active = media.classList.contains('is-lb-fullscreen');
    if (active && !close) close = mount();
    if (!active && close) { close(); close = null; }
  }
  observer.observe(media,{attributes:true,attributeFilter:['class']});
  sync();
  return () => { observer.disconnect(); close?.(); };

  function mount() {
    const host = doc.createElement('div');
    host.className = 'lb-bili-hud';
    host.style.cssText = 'position:absolute;inset:0;z-index:10;pointer-events:none';
    const root = host.attachShadow({mode:'open'});
    root.innerHTML = template;
    // no-tooltip.js 只看得到宿主元素、进不了 shadow root：这里自己把 title 摘掉（按钮都有 aria-label），悬停不出气泡
    for (const el of root.querySelectorAll('[title]')) { if (!el.hasAttribute('aria-label')) el.setAttribute('aria-label', el.title); el.removeAttribute('title'); }
    const get = id => root.getElementById(id);
    const button = name => get('btn-'+name);
    const old = name => bar.querySelector('.lb-video-'+name+',.lb-player-'+name);
    const title = media.querySelector('.lb-player-fs-title');
    const pick = old('pick');
    const original = v.controls;
    const saved = [bar,title].filter(Boolean).map(el=>[el,el.style.cssText]);
    for (const [el] of saved) el.style.setProperty('display','none','important');
    media.__lbCinema = true;
    v.controls = false;
    media.appendChild(host);
    const abort = new win.AbortController();
    const listen = (el,type,fn) => el.addEventListener(type,fn,{signal:abort.signal});
    const stage = root.querySelector('.stage-frame');
    const label = title?.textContent?.split(' · ') || [];
    get('top-badge').textContent = label.length>1 ? label.shift() : 'B站';
    get('top-title').textContent = label.join(' · ') || meta.title || itemId;
    get('dm-input').replaceWith(field);
    if(pick) {
      const head=media.querySelector('.lb-player-fs-drawer-head');
      for(const name of ['prev','next']) {
        const nav=old(name).cloneNode(true);
        nav.onclick=()=>old(name).click();
        head.lastElementChild.before(nav);
        abort.signal.addEventListener('abort',()=>nav.remove());
      }
    }
    get('dm-send-btn').before(retry);
    get('dm-send-btn').onpointerdown = e=>e.preventDefault();
    get('dm-send-btn').onclick = e=>{ e.preventDefault(); fsBtn.click(); };
    root.addEventListener('keydown',e=>e.stopPropagation());
    for (const type of ['click','dblclick']) root.addEventListener(type,e=>e.stopPropagation());
    let timer;
    function wake() {
      stage.classList.add('hud-on');
      clearTimeout(timer);
      timer = setTimeout(()=>{
        if (!v.paused && root.activeElement!==field && panel.hidden && !root.querySelector('.hud-bottom:hover'))
          stage.classList.remove('hud-on');
      },2200);
    }
    for (const type of ['pointermove','pointerdown','focusin','focusout']) listen(media,type,wake);
    const fav = button('fav');
    function star(on) {
      fav.setAttribute('aria-pressed',String(on));
      fav.setAttribute('aria-label',on ? '取消收藏 (S)' : '收藏 (S)');
    }
    fav.disabled = true;
    readStar().then(star).catch(()=>{}).finally(()=>{fav.disabled=false;});   // 读不出就当没收藏，按钮照样能点
    const ref = ws.on('link-brain:star',(id,on)=>{if(id===itemId) star(on);});
    fav.onclick = async ()=>{
      fav.disabled = true;
      try { star((await plugin.starNote(itemId,fav.getAttribute('aria-pressed')!=='true')).starred); }
      catch(e){say(e.message,'warn');}
      finally {fav.disabled=false;}
    };
    button('play').onclick = ()=>v.paused?v.play():v.pause();
    button('mute').onclick = ()=>{v.muted=!v.muted;};
    get('vol-range').oninput = e=>{v.muted=false;v.volume=e.target.value/100;};
    button('loop').onclick = ()=>{old('loop').click();state();};
    const rates = doc.createElement('div');
    rates.style.cssText='position:absolute;bottom:96px;display:grid;gap:3px;background:#17171bec;padding:6px;border-radius:12px;box-shadow:0 4px 24px #0006';
    rates.hidden=true;
    button('speed').after(rates);
    for (const rate of (pick?[2,1.5,1.25,1,0.75]:[3,2,1.5,1.25,1,0.75])) {
      const opt=doc.createElement('button');
      opt.className='hud-btn';
      opt.textContent=rate+'×';
      opt.style.width='72px';
      opt.onclick=()=>{
        rates.hidden=true;
        if (pick) {
          old('speed').setRate(rate);
        } else {
          v.playbackRate=rate;
          old('speed').textContent=rate+'×';
        }
      };
      rates.appendChild(opt);
    }
    button('speed').onclick=()=>{
      rates.hidden=!rates.hidden;
      rates.style.left=(button('speed').getBoundingClientRect().left-host.getBoundingClientRect().left-18)+'px';
      for(const opt of rates.children) opt.style.background=opt.textContent===v.playbackRate+'×'?'#ffffff28':'';
    };
    listen(media,'pointerdown',e=>{
      if(!e.composedPath().includes(button('speed')) && !e.composedPath().includes(rates)) rates.hidden=true;
    });
    button('dm-toggle').onclick = ()=>toggleBtn.click();
    button('dm-cfg').onclick = ()=>menuBtn.click();
    button('exit-fs').onclick = ()=>old('full').click();
    const leave = async ()=>{
      v.pause();
      await require('./media-nav.js').fullscreen.exit(media);
    };
    const continuous = doc.createElement('button');
    continuous.className='hud-btn';
    continuous.textContent='连播';
    continuous.setAttribute('aria-label','按标签连播');
    continuous.style.cssText='padding:0 10px';
    fav.before(continuous);
    continuous.onclick = async ()=>{
      await leave();
      if(pick) plugin.playerUI.openTagPicker({itemId});
      else old('playlist').click();
    };

    const episodes = button('episodes');
    if (pick) episodes.onclick = ()=>pick.click();
    else {
      const list=doc.createElement('div');
      list.style.cssText='position:absolute;right:16px;bottom:96px;display:grid;gap:4px;width:min(360px,85vw);max-height:55vh;overflow:auto;background:#161619ed;border:1px solid #ffffff26;padding:12px;border-radius:12px;color:white';
      list.hidden=true;
      episodes.after(list);
      listen(media,'pointerdown',e=>{
        if(!e.composedPath().includes(list)&&!e.composedPath().includes(episodes)) list.hidden=true;
      });
      episodes.onclick=async()=>{
        list.hidden=!list.hidden;
        if(list.hidden)return;
        list.textContent='正在读取选集…';
        const group=await plugin.playerUI.partsFor(itemId);
        list.textContent=group?.ok?'选集':'暂无其他本地分集';
        if(!group?.ok)return;
        group.items.forEach((it,i)=>{
          const row=doc.createElement('button');
          const part=it.item_id.match(/_p(\d+)$/)?.[1]||1;
          row.textContent='P'+part+'  '+it.title;
          row.style.cssText='text-align:left;padding:8px;border-radius:6px;line-height:1.5';
          if(it.item_id===itemId) {
            row.style.background='#ffffff26';
            row.onclick=()=>{list.hidden=true;};
          } else row.onclick=async()=>{
            await leave();
            const view=await plugin.playerUI.startPlaylist({...group,start_index:i});
            await view.toggleFull();
          };
          list.appendChild(row);
        });
      };
    }
    const pip = button('pip');
    pip.hidden = !doc.pictureInPictureEnabled;
    pip.onclick = async ()=>{
      try { if(doc.pictureInPictureElement===v) await doc.exitPictureInPicture(); else await v.requestPictureInPicture(); }
      catch(e){say(e.message,'warn');}
    };
    function state(){
      get('ico-play').innerHTML = v.paused?'<path d="M8 5v14l11-7z"/>':'<path d="M6 5h4v14H6zm8 0h4v14h-4z"/>';
      button('play').setAttribute('aria-label',v.paused?'播放':'暂停');
      button('loop').setAttribute('aria-pressed',String(v.loop));
      button('speed').textContent = v.playbackRate+'×';
      const vol = v.muted?0:v.volume;
      get('vol-range').value = vol*100;
      get('ico-vol').innerHTML = vol===0
          ? '<path d="M16.5 12c0-1.77-1.02-3.29-2.5-4.03v2.21l2.45 2.45c.03-.2.05-.41.05-.63zm2.5 0c0 .94-.2 1.82-.54 2.64l1.51 1.51A8.796 8.796 0 0 0 21 12c0-4.28-2.99-7.86-7-8.77v2.06c2.89.86 5 3.54 5 6.71zM4.27 3 3 4.27 7.73 9H3v6h4l5 5v-6.73l4.25 4.25c-.67.52-1.42.93-2.25 1.18v2.06a8.99 8.99 0 0 0 3.69-1.81L19.73 21 21 19.73l-9-9L4.27 3zM12 4 9.91 6.09 12 8.18V4z"/>'
          : '<path d="M3 9v6h4l5 5V4L7 9H3zm13.5 3c0-1.77-1.02-3.29-2.5-4.03v8.05c1.48-.73 2.5-2.25 2.5-4.02zM14 3.23v2.06c2.89.86 5 3.54 5 6.71s-2.11 5.85-5 6.71v2.06c4.01-.91 7-4.49 7-8.77s-2.99-7.86-7-8.77z"/>';
      pip.setAttribute('aria-pressed',String(doc.pictureInPictureElement===v));
      wake();
    }
    for(const type of ['pause','play','volumechange','ratechange','enterpictureinpicture','leavepictureinpicture']) listen(v,type,state);
    const dm = ()=>{
      const on = toggleBtn.getAttribute('aria-pressed')==='true';

      button('dm-toggle').setAttribute('aria-pressed',String(on));
      get('ico-dm-toggle').innerHTML = on?DM_SVG_ON:DM_SVG_OFF;
    };
    const watch = new win.MutationObserver(dm);
    watch.observe(toggleBtn,{attributes:true,attributeFilter:['aria-pressed']});
    const scrub = get('scrub-wrap'), preview = get('scrub-preview');
    const duration = ()=>Number.isFinite(v.duration)?v.duration:0;
    const fmt = s=>[Math.floor(s/60),Math.floor(s%60)].map(x=>String(x).padStart(2,'0')).join(':');
    function progress(){
      const d=duration(), t=v.currentTime, pct=d?t/d*100:0;
      get('edge-cur').textContent=fmt(t);
      get('edge-dur').textContent=fmt(d);
      get('scrub-fill').style.width=get('scrub-thumb').style.left=pct+'%';
      root.querySelector('.scrub-buffer').style.width=(d&&v.buffered.length?v.buffered.end(v.buffered.length-1)/d*100:0)+'%';
      scrub.setAttribute('aria-valuemax',d);
      scrub.setAttribute('aria-valuenow',Math.floor(t));
    }
    for(const type of ['timeupdate','durationchange','progress','seeking']) listen(v,type,progress);
    scrub.onpointermove = e=>{
      const r=scrub.getBoundingClientRect(), x=Math.max(0,Math.min(1,(e.clientX-r.left)/r.width));
      get('scrub-preview-time').textContent=fmt(x*duration());
      preview.style.left=x*100+'%';
      preview.classList.add('is-show');
      if(scrub.hasPointerCapture(e.pointerId) && duration()) v.currentTime=x*duration();
    };
    scrub.onpointerdown=e=>{scrub.setPointerCapture(e.pointerId);scrub.onpointermove(e);};
    scrub.onpointerleave=()=>preview.classList.remove('is-show');
    scrub.onkeydown=e=>{if(e.key==='ArrowLeft'||e.key==='ArrowRight')v.currentTime+=e.key==='ArrowLeft'?-5:5;};
    listen(doc,'keydown',e=>{
      if(e.defaultPrevented||e.ctrlKey||e.altKey||e.metaKey||e.isComposing||e.target.closest?.('input,textarea,[contenteditable=true]'))return;
      const name=({s:'fav',l:'loop',f:'exit-fs',' ':'play'})[e.key.toLowerCase()];
      if(name){e.preventDefault();button(name).click();wake();}
    });
    state();dm();progress();
    return ()=>{
      abort.abort();watch.disconnect();clearTimeout(timer);ws.offref(ref);
      ctl.fsBox.prepend(field,retry);

      host.remove();
      for(const [el,css] of saved) el.style.cssText=css;
      delete media.__lbCinema;
      v.controls=original;
      media.__lbFsSync?.();
    };
  }
};

