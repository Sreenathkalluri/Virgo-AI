export type Message = { role: 'user' | 'assistant'; text: string; sentAt: string; responseMs?: number };

export type Conversation = {
  id: string;
  hotel: string;
  date: string;
  updatedAt: string;
  messages: Message[];
};
