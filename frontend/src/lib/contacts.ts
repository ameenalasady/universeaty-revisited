export const isValidEmail = (value: string) => /\S+@\S+\.\S+/.test(value);

// Ten digits, maybe after a 1. The backend checks that the area code is Canadian.
export const isValidPhone = (value: string) => /^1?\d{10}$/.test(value.replace(/[\s().+-]/g, ""));
