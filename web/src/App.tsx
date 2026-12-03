import { useEffect, useRef, useState, useSyncExternalStore, type CSSProperties } from "react";
import { interruptedTurns, runningTurn } from "./lib/chat";
import { StoreProvider } from "./store";
import { Notices, StatusBar } from "./sections/StatusBar";
import { Perception, PerceptionStrip } from "./sections/Perception";
import { Sensors } from "./sections/Sensors";
import { Decisions } from "./sections/Decisions";
import { CurrentSession } from "./sections/CurrentSession";
import { History } from "./sections/History";
import { Profile } from "./sections/Profile";
import { RawEvents } from "./sections/RawEvents";
import { ChatDrawer, useChatTurns, useChatWidth } from "./sections/ChatDrawer";
import { VideoProvider } from "./sections/videoContext";
import { Panel, Segmented } from "./components/ui";
import { DevicesPage } from "./sections/Devices";
import { useRoute } from "./lib/route";

type Tab = "current" | "history" | "profile" | "events";
const TABS: { value: Tab; label: string }[] = [
  { value: "current", label: "当前会话" },
  { value: "history", label: "历史会话" },
  { value: "profile", label: "个人画像" },
  { value: "events", label: "原始事件" },
];

// Below this main-area width the 「视频和感知」 column folds into a summary strip; the gap avoids flapping.
const NARROW_BELOW = 1240;
/** After a page switch, clicks on the new page's controls are ignored for this long. */
const SWITCH_GUARD_MS = 400;
const WIDE_FROM = 1260;

/** Whether the main area is too narrow for three full columns (typically with the chat drawer open). */
function useNarrow(ref: React.RefObject<HTMLElement>, page: string) {
  const [narrow, setNarrow] = useState(false);
  useEffect(() => {
    const element = ref.current;
    if (!element) return;
    const observer = new ResizeObserver(() => {
      const width = element.clientWidth;
      setNarrow((current) => (current ? width < WIDE_FROM : width < NARROW_BELOW));
    });
    observer.observe(element);
    return () => observer.disconnect();
  }, [ref, page]);
  return narrow;
}

function Dashboard() {
  const [chatOpen, setChatOpen] = useState(false);
  const [chatWidth, setChatWidth] = useChatWidth();
  const [resizing, setResizing] = useState(false);
  const [tab, setTab] = useState<Tab>("current");
  const route = useRoute();
  const mainRef = useRef<HTMLElement>(null);
  const chatButton = useRef<HTMLButtonElement>(null);
  // Closing from inside the drawer returns focus to the status-bar button instead of leaving it on <body>.
  const closeChat = () => {
    setChatOpen(false);
    chatButton.current?.focus();
  };
  const narrow = useNarrow(mainRef, route.page);
  // A page switch starts at the top; a focus request scrolls on its own.
  const switchedAt = useRef<{ page: string; at: number }>({ page: route.page, at: -Infinity });
  useEffect(() => {
    if (!route.focus) window.scrollTo(0, 0);
    if (switchedAt.current.page !== route.page) switchedAt.current = { page: route.page, at: performance.now() };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [route.page]);
  // A click (or the second click of a double click) that started on the previous page must not land on a button of
  // the page that just appeared under the pointer, such as the home page's enrol or restart buttons.
  const guardSwitchClick = (event: React.MouseEvent<HTMLElement>) => {
    if (performance.now() - switchedAt.current.at > SWITCH_GUARD_MS) return;
    if (!(event.target as HTMLElement).closest("button, [role='radio'], input, a")) return;
    event.preventDefault();
    event.stopPropagation();
  };
  const turns = useChatTurns();
  // Same source as the drawer: an interrupted turn is not shown as running.
  const interrupted = useSyncExternalStore(interruptedTurns.subscribe, interruptedTurns.get);
  const chatBusy = runningTurn(turns, interrupted) !== null;
  return (
    <div className={`app${chatOpen ? " chat-open" : ""}`} style={{ "--drawer-w": `${chatWidth}px` } as CSSProperties}>
      <StatusBar page={route.page} chatOpen={chatOpen} onToggleChat={() => setChatOpen(!chatOpen)} chatBusy={chatBusy} chatButtonRef={chatButton} />
      <VideoProvider>
      <div className="layout">
        {route.page === "devices" ? (
          <main className="main devices" ref={mainRef} aria-label="设备" onClickCapture={guardSwitchClick}>
            <Notices />
            <DevicesPage focus={route.focus} />
          </main>
        ) : (
        <main className={`main${narrow ? " narrow" : ""}`} ref={mainRef} aria-label="监控" onClickCapture={guardSwitchClick}>
          <Notices />
          <div className="top-grid">
            {narrow ? <PerceptionStrip /> : <Perception />}
            <Sensors />
            <Decisions />
          </div>
          <Panel title="会话和历史" id="sessions"
            actions={<Segmented label="会话和历史" value={tab} onChange={setTab} options={TABS} />}>
            {tab === "current" && <CurrentSession />}
            {tab === "history" && <History />}
            {tab === "profile" && <Profile />}
            {tab === "events" && <RawEvents />}
          </Panel>
        </main>
        )}
        <ChatDrawer open={chatOpen} onClose={closeChat} width={chatWidth} onResize={setChatWidth}
          resizing={resizing} setResizing={setResizing} />
      </div>
      </VideoProvider>
    </div>
  );
}

export function App() {
  return (
    <StoreProvider>
      <Dashboard />
    </StoreProvider>
  );
}
