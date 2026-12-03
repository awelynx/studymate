import { useEffect, useRef, useState, useSyncExternalStore, type CSSProperties } from "react";
import { interruptedTurns, runningTurn } from "./lib/chat";
import { StoreProvider, useStore } from "./store";
import { Notices, StatusBar } from "./sections/StatusBar";
import { Perception, PerceptionStrip, VideoArea } from "./sections/Perception";
import { Sensors, SourceTable } from "./sections/Sensors";
import { Decisions } from "./sections/Decisions";
import { CurrentSession } from "./sections/CurrentSession";
import { ModeSwitch } from "./sections/InteractionMode";
import { History } from "./sections/History";
import { Profile } from "./sections/Profile";
import { RawEvents } from "./sections/RawEvents";
import { DecisionModelPanel } from "./sections/DecisionModel";
import { ChatDrawer, useChatTurns, useChatWidth } from "./sections/ChatDrawer";
import { VideoProvider } from "./sections/videoContext";
import { Panel, Segmented } from "./components/ui";
import { DeviceOverview, ManualControl, SignalsPanel, useDevicePolling, useFocusTarget } from "./sections/Devices";
import { ActionLog } from "./sections/Actions";
import { useRoute } from "./lib/route";
import { RecordApp, useIsRecord } from "./record/RecordView";

type Tab = "history" | "profile" | "model" | "events";
const TABS: { value: Tab; label: string }[] = [
  { value: "history", label: "历史会话" },
  { value: "profile", label: "个人画像" },
  { value: "model", label: "决策模型" },
  { value: "events", label: "原始事件" },
];

// Below this main-area width the 「视频和感知」 column folds into a summary strip; the gap avoids flapping.
const NARROW_BELOW = 1240;
const WIDE_FROM = 1260;
/** Matches `@container main (max-width: 900px)`: below it the columns stack. */
const STACKED_BELOW = 901;

/** Whether the main area is too narrow for three full columns (typically with the chat drawer open). */
function useNarrow(ref: React.RefObject<HTMLElement>) {
  const [narrow, setNarrow] = useState(false);
  useEffect(() => {
    const element = ref.current;
    if (!element) return;
    const observer = new ResizeObserver(() => {
      const width = element.clientWidth;
      // A phone-width main area stacks everything in one column instead (see styles.css), with the full block.
      if (width < STACKED_BELOW) setNarrow(false);
      else setNarrow((current) => (current ? width < WIDE_FROM : width < NARROW_BELOW));
    });
    observer.observe(element);
    return () => observer.disconnect();
  }, [ref]);
  return narrow;
}

function Dashboard() {
  const [chatOpen, setChatOpen] = useState(false);
  const [chatWidth, setChatWidth] = useChatWidth();
  const [resizing, setResizing] = useState(false);
  const [tab, setTab] = useState<Tab>("history");
  const route = useRoute();
  const { devices } = useStore();
  const mainRef = useRef<HTMLElement>(null);
  const chatButton = useRef<HTMLButtonElement>(null);
  // Closing from inside the drawer returns focus to the status-bar button instead of leaving it on <body>.
  const closeChat = () => {
    setChatOpen(false);
    chatButton.current?.focus();
  };
  const narrow = useNarrow(mainRef);
  useDevicePolling();
  useFocusTarget(route.focus, devices.loaded);
  const turns = useChatTurns();
  // Same source as the drawer: an interrupted turn is not shown as running.
  const interrupted = useSyncExternalStore(interruptedTurns.subscribe, interruptedTurns.get, interruptedTurns.get);
  const chatBusy = runningTurn(turns, interrupted) !== null;
  return (
    <div className={`app${chatOpen ? " chat-open" : ""}`} style={{ "--drawer-w": `${chatWidth}px` } as CSSProperties}>
      <StatusBar chatOpen={chatOpen} onToggleChat={() => setChatOpen(!chatOpen)} chatBusy={chatBusy} chatButtonRef={chatButton} />
      <VideoProvider>
      <div className="layout">
        {/* One page, in the order of 「what is happening right now」: devices, picture and perception, readings,
            decisions; then the only block that moves the board, the current session, and the records below. */}
        <main className={`main${narrow ? " narrow" : ""}`} ref={mainRef} aria-label="StudyMate 面板">
          <Notices />
          <DeviceOverview />
          {/* Row heights follow the perception column: the action log and the decision feed fill the rest and scroll. */}
          <div className="top-grid">
            {narrow ? <PerceptionStrip /> : <Perception />}
            <div className="readings-stack">
              <Sensors />
              <ActionLog />
            </div>
            <Decisions />
          </div>
          {narrow && <VideoArea narrow />}
          <ManualControl />
          <Panel title="当前会话" id="sessions" className="session-panel" actions={<ModeSwitch />}>
            <CurrentSession />
          </Panel>
          <section className="records-block" aria-labelledby="records-title">
            <h2 id="records-title" className="block-title">记录和明细</h2>
            <SignalsPanel sourceTable={(
              <details className="source-details">
                <summary>按服务来源看（/health）</summary>
                <SourceTable />
              </details>
            )} />
            <Panel title="历史和画像" id="records"
              actions={<Segmented label="历史和画像" value={tab} onChange={setTab} options={TABS} />}>
              {tab === "history" && <History />}
              {tab === "profile" && <Profile />}
              {tab === "model" && <DecisionModelPanel />}
              {tab === "events" && <RawEvents />}
            </Panel>
          </section>
        </main>
        <ChatDrawer open={chatOpen} onClose={closeChat} width={chatWidth} onResize={setChatWidth}
          resizing={resizing} setResizing={setResizing} />
      </div>
      </VideoProvider>
    </div>
  );
}

export function App() {
  // #/record is the full-screen view for the demo video; it has its own store and is not one of the panel's tabs.
  const record = useIsRecord();
  if (record) return <RecordApp />;
  return (
    <StoreProvider>
      <Dashboard />
    </StoreProvider>
  );
}
