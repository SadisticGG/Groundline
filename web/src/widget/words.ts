export type Language = "en" | "ru";

const en = {
  open: "Open chat",
  close: "Close chat",
  title: "Support",
  hello: "Ask about delivery, returns or your products. The answers come from our documentation.",
  placeholder: "Your question",
  send: "Send",
  person: "Call a person",
  bot: "Assistant",
  you: "You",
  waiting: "A colleague has been called",
  with: (name: string) => `${name} is answering`,
  typing: "Writing a reply",
  sources: "Sources",
  order: "Your order data",
  failed: "Not sent.",
  retry: "Try again",
  busy: "Too many messages. Please wait a minute.",
  full: "The assistant has reached its limit for today. Please come back tomorrow.",
  offline: "No connection. Trying again.",
};

const ru: typeof en = {
  open: "Открыть чат",
  close: "Закрыть чат",
  title: "Поддержка",
  hello: "Спросите о доставке, возврате или товарах. Ответы берутся из нашей документации.",
  placeholder: "Ваш вопрос",
  send: "Отправить",
  person: "Позвать человека",
  bot: "Ассистент",
  you: "Вы",
  waiting: "Сотрудник уже позван",
  with: (name) => `Отвечает ${name}`,
  typing: "Пишет ответ",
  sources: "Источники",
  order: "Данные вашего заказа",
  failed: "Не отправлено.",
  retry: "Повторить",
  busy: "Слишком много сообщений. Подождите минуту.",
  full: "На сегодня лимит ассистента исчерпан. Напишите, пожалуйста, завтра.",
  offline: "Нет связи. Пробую снова.",
};

export const words = { en, ru };
