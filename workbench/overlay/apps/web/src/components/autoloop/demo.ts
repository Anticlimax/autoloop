import { columnKeys, columns, type Board, type Decision, type Project, type Task } from "./model";

const projects: Project[] = [
  {
    slug: "login",
    name: "登录页改版",
    health: "attention",
    running: 4,
    in_review: 1,
    pending_decisions: 2,
    done: 7,
  },
  {
    slug: "payments",
    name: "支付网关重构",
    health: "attention",
    running: 2,
    in_review: 2,
    pending_decisions: 1,
    done: 1,
  },
  {
    slug: "access",
    name: "权限中心",
    health: "healthy",
    running: 3,
    in_review: 0,
    pending_decisions: 0,
    done: 4,
  },
  {
    slug: "mobile",
    name: "移动端体验",
    health: "healthy",
    running: 3,
    in_review: 0,
    pending_decisions: 0,
    done: 0,
  },
  {
    slug: "billing",
    name: "账单中心",
    health: "paused",
    running: 0,
    in_review: 0,
    pending_decisions: 0,
    done: 0,
  },
];
export const demoItems: Decision[] = [
  {
    gate_id: "preview",
    project_slug: "login",
    project_name: "登录页改版",
    task_key: "demo-login-preview",
    task_title: "登录页是否先发布预览给市场部看？",
    summary: "改版已通过自动检查，只差你点头就能生成预览链接。",
    why_now: "市场部今天 18:00 前要拿到素材，再等就要顺延到下周。",
    options: [
      { key: "preview", label: "先发预览", recommended: true },
      { key: "publish", label: "正式发布", recommended: false },
      { key: "defer", label: "再等一天", recommended: false },
    ],
    waiting_minutes: 130,
    reminder_count: 2,
  },
  {
    gate_id: "fallback",
    project_slug: "login",
    project_name: "登录页改版",
    task_key: "demo-login-fallback",
    task_title: "是否保留旧版登录入口一周？",
    summary: "新版入口已准备好，旧入口可保留一周方便过渡。",
    why_now: "客服今天要更新答疑文档，需要先确定两个入口会并行多久。",
    options: [
      { key: "keep", label: "保留一周", recommended: true },
      { key: "retire", label: "现在关闭", recommended: false },
    ],
    waiting_minutes: 35,
    reminder_count: 1,
  },
  {
    gate_id: "payment-limit",
    project_slug: "payments",
    project_name: "支付网关重构",
    task_key: "demo-payments-limit",
    task_title: "新版退款流程先开放给多少门店？",
    summary: "退款流程已通过演练，可以先在小批门店验证。",
    why_now: "今天 17:00 前确认名单，门店才能赶上明天的巡检。",
    options: [
      { key: "pilot", label: "先开放三家", recommended: true },
      { key: "advance", label: "扩大到十家", recommended: false },
    ],
    waiting_minutes: 18,
    reminder_count: 0,
  },
];

export const demoCard = {
  preview: { step: 2, steps: 5, minutes: 12, danger: "defer" },
  fallback: { step: 3, steps: 5, minutes: 8, danger: "retire" },
  "payment-limit": { step: 1, steps: 5, minutes: 15, danger: "" },
} satisfies Record<string, { step: number; steps: number; minutes: number; danger: string }>;

const work: Record<
  string,
  { running: string[]; review: string[]; ready: string[]; done: string[] }
> = {
  login: {
    running: [
      "核对预览页面的手机布局",
      "梳理新旧登录入口",
      "更新登录失败提示",
      "检查短信验证码流程",
    ],
    review: ["核对登入后的返回路径"],
    ready: ["整理客服答疑文档", "更新账号安全说明", "安排首轮体验访谈"],
    done: [
      "验证验证码输入体验",
      "补齐弱网提示",
      "完成登录页视觉稿",
      "整理登录入口清单",
      "复核短信文案",
      "核对异常跳转",
      "检查退出入口",
    ],
  },
  payments: {
    running: ["检查退款失败后的重试", "核对退款到账时间"],
    review: ["验收首批退款演练", "核对收款对账结果"],
    ready: ["整理试点门店名单"],
    done: ["完成旧退款流程盘点"],
  },
  access: {
    running: ["梳理门店角色", "检查管理员授权", "补齐离职人员权限回收"],
    review: [],
    ready: ["安排门店访谈"],
    done: ["建立权限清单", "梳理角色命名", "核对授权入口", "统一门店账号规则"],
  },
  mobile: {
    running: ["检查页面触控范围", "核对底部导航", "整理横屏体验问题"],
    review: [],
    ready: ["安排平板验收"],
    done: [],
  },
  billing: { running: [], review: [], ready: ["核对月度账单范围"], done: [] },
};

export function demoBoard(
  slug: string,
  handled: Set<string>,
  deferred: Set<string> = new Set(),
): Board | null {
  const project = projects.find((item) => item.slug === slug);
  if (!project) return null;
  const tasks = work[slug];
  if (!tasks) return null;
  const identified = demoItems.filter((item) => item.project_slug === slug);
  const decisionTask = (item: Decision, status: string): Task => ({
    title: item.task_title,
    task_key: item.task_key,
    status_label: status,
    priority: "",
    updated_label: "",
  });
  const rows = (names: string[], status: string): Task[] =>
    names.map((title) => ({
      title,
      task_key: title,
      status_label: status,
      priority: "",
      updated_label: "",
    }));
  const lists = {
    waiting_human: identified
      .filter((item) => !handled.has(item.gate_id) || deferred.has(item.gate_id))
      .map((item) =>
        decisionTask(
          item,
          deferred.has(item.gate_id)
            ? "已暂缓，等待重新确认"
            : `等你拍板 · ${item.options.length} 个选项`,
        ),
      ),
    in_progress: rows(tasks.running, "正在推进"),
    in_review: [
      ...identified
        .filter((item) => handled.has(item.gate_id) && !deferred.has(item.gate_id))
        .map((item) => decisionTask(item, "已拍板，待验收")),
      ...rows(tasks.review, "待你验收"),
    ],
    ready: rows(tasks.ready, "等待前置任务"),
    done: rows(tasks.done, "已完成").map((task, index) => ({
      ...task,
      updated_label: index < 3 ? `今天 14:${20 - index * 5}` : "昨天",
    })),
  };
  return {
    project,
    columns: columnKeys.map((key) => ({ key, label: columns[key].label, tasks: lists[key] })),
  };
}

export interface Event {
  id: string;
  daysAgo: number;
  time: string;
  slug?: string;
  taskKey?: string;
  title: string;
  detail?: string;
  tone: "warning" | "success" | "info" | "danger" | "neutral";
  unread?: boolean;
}
