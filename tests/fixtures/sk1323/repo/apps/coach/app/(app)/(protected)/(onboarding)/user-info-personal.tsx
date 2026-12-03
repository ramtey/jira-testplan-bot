import React, { useEffect, useRef } from "react";
import { Platform } from "react-native";
import { Input } from "@/components/ui/input";
import { KeyboardAccessoryView } from "@/components/ui/keyboard-accessory-view";
import { useKeyboardFieldNavigation } from "@/hooks/useKeyboardFieldNavigation";
import { NextButton } from "@/components/onboarding/NextButton";

export default function UserInfoPersonal() {
	const firstNameRef = useRef(null);
	const lastNameRef = useRef(null);
	const { accessoryProps, inputProps } = useKeyboardFieldNavigation({
		firstName: () => firstNameRef.current?.focus(),
		lastName: () => lastNameRef.current?.focus(),
	});

	useEffect(() => {
		if (Platform.OS === "ios") firstNameRef.current?.focus();
	}, []);

	return (
		<>
			<Input ref={firstNameRef} placeholder="First name" {...inputProps("firstName")} />
			<Input ref={lastNameRef} placeholder="Last name" {...inputProps("lastName")} />
			<KeyboardAccessoryView {...accessoryProps} />
			<NextButton href="/(app)/(protected)/(onboarding)/deals-closed" />
		</>
	);
}
