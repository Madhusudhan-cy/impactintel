import apiClient from './client';

export const chatApi = {
  ask: (owner, repo, payload) =>
    apiClient(`/repos/${owner}/${repo}/chat`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  getHistory: (owner, repo, conversationId) =>
    apiClient(`/repos/${owner}/${repo}/chat/${conversationId}`),
  listChats: (owner, repo) =>
    apiClient(`/repos/${owner}/${repo}/chats`),
  deleteChat: (owner, repo, conversationId) =>
    apiClient(`/repos/${owner}/${repo}/chat/${conversationId}`, {
      method: 'DELETE',
    }),
  getMemory: (owner, repo) =>
    apiClient(`/repos/${owner}/${repo}/memory`),
  addMemory: (owner, repo, fact) =>
    apiClient(`/repos/${owner}/${repo}/memory`, {
      method: 'POST',
      body: JSON.stringify({ fact }),
    }),
  deleteMemory: (owner, repo, index) =>
    apiClient(`/repos/${owner}/${repo}/memory/${index}`, {
      method: 'DELETE',
    }),
};
