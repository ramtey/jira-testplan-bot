import React from "react";
import { InputAccessoryView, Pressable, View } from "react-native";
import { Text } from "@/components/ui/text";

export type KeyboardAccessoryViewProps = {
	nativeID: string;
	onPrevious?: () => void;
	onNext?: () => void;
	onDone: () => void;
};

/** A bar above the keyboard with previous / next field arrows and Done. */
export function KeyboardAccessoryView({ nativeID, onPrevious, onNext, onDone }: KeyboardAccessoryViewProps) {
	return (
		<InputAccessoryView nativeID={nativeID}>
			<View>
				<Pressable accessibilityRole="button" accessibilityLabel="Previous field" disabled={!onPrevious} onPress={onPrevious}>
					<Text>▲</Text>
				</Pressable>
				<Pressable accessibilityRole="button" accessibilityLabel="Next field" disabled={!onNext} onPress={onNext}>
					<Text>▼</Text>
				</Pressable>
				<Pressable accessibilityRole="button" accessibilityLabel="Done" onPress={onDone}>
					<Text>Done</Text>
				</Pressable>
			</View>
		</InputAccessoryView>
	);
}
