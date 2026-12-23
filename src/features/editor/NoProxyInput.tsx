import { useState } from "react";

interface NoProxyInputProps {
  value: string[];
  onChange: (value: string) => void;
}

// Keeps the typed text until the field loses focus. Showing only the parsed list
// would remove a trailing comma before the next entry can be typed.
export function NoProxyInput({ value, onChange }: NoProxyInputProps) {
  const [typedText, setTypedText] = useState<string | null>(null);

  return (
    <input
      value={typedText ?? value.join(",")}
      onChange={(event) => {
        setTypedText(event.currentTarget.value);
        onChange(event.currentTarget.value);
      }}
      onBlur={(event) => {
        // Switching to another window also fires blur, but the field keeps the focus.
        if (document.activeElement !== event.currentTarget) {
          setTypedText(null);
        }
      }}
      placeholder="localhost,127.0.0.1,::1"
    />
  );
}
