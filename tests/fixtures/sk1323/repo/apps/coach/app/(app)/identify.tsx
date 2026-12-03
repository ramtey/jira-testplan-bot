import React, { useState } from "react";
import { Button } from "@/components/ui/button";
import { Text } from "@/components/ui/text";
import SignIn from "@/components/auth/SignIn";
import SignUp from "@/components/auth/SignUp";
import ForgotPassword from "@/components/auth/ForgotPassword";

type Sheet = "signIn" | "signUp" | "forgotPassword" | null;

export default function Identify() {
	const [activeSheet, setActiveSheet] = useState<Sheet>(null);
	const close = () => setActiveSheet(null);
	// Small timeout so the first sheet starts closing before the second opens.
	const handleSwitchToSignUp = () => { close(); setTimeout(() => setActiveSheet("signUp"), 150); };
	const handleSwitchToSignIn = () => { close(); setTimeout(() => setActiveSheet("signIn"), 150); };
	const handleSwitchToForgotPassword = () => { close(); setTimeout(() => setActiveSheet("forgotPassword"), 150); };

	return (
		<>
			<Button onPress={() => setActiveSheet("signUp")}><Text>Create Account</Text></Button>
			<Button variant="outline" onPress={() => setActiveSheet("signIn")}><Text>Sign In</Text></Button>
			{activeSheet === "signUp" && (
				<SignUp
					onClose={close}
					onSwitchToSignIn={handleSwitchToSignIn}
				/>
			)}
			{activeSheet === "signIn" && (
				<SignIn
					onClose={close}
					onSwitchToSignUp={handleSwitchToSignUp}
					onSwitchToForgotPassword={handleSwitchToForgotPassword}
				/>
			)}
			{activeSheet === "forgotPassword" && (
				<ForgotPassword onClose={close} onSwitchToSignIn={handleSwitchToSignIn} />
			)}
		</>
	);
}
