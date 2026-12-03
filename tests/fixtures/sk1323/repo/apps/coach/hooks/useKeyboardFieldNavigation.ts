import { useMemo, useState } from "react";
import { Keyboard } from "react-native";

/** Ordered field focusers → props for KeyboardAccessoryView and for each input. */
export function useKeyboardFieldNavigation(fields: Record<string, () => void>) {
	const order = Object.keys(fields);
	const [current, setCurrent] = useState(order[0]);
	const i = order.indexOf(current);
	const accessoryProps = useMemo(() => ({
		nativeID: "keyboard-field-nav",
		onPrevious: i > 0 ? () => fields[order[i - 1]]() : undefined,
		onNext: i < order.length - 1 ? () => fields[order[i + 1]]() : undefined,
		onDone: () => Keyboard.dismiss(),
	}), [i]);
	const inputProps = (name: string) => ({
		inputAccessoryViewID: "keyboard-field-nav",
		onFocus: () => setCurrent(name),
	});
	return { accessoryProps, inputProps };
}
